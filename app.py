import os
import hmac
import hashlib
import re
import base64
import json
import csv
import io
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, flash, abort, Response, send_file
from models import db, Utilisateur, Compteur, Consommation, Prediction, Alerte, Notification, Session as UserSession, GatewayNonce
from data_processor import decouper_conso_mensuelle
from ai_engine import AIPredictor, TREND_PEAK_ALERT_PROBA
from werkzeug.security import generate_password_hash, check_password_hash
import pandas as pd
from datetime import datetime, timedelta
import calendar
import threading
import time
import uuid
from functools import wraps

# --- CONFIGURATION DES SEUILS ET PARAMÈTRES IA ---
# Convention temporelle : toutes les dates applicatives utilisent l'heure locale serveur (datetime.now()).
DEFAULT_SEUIL = 10.0             # Seuil d'eau par défaut (Litres)
LEAK_MULTIPLIER = 2.2            # Multiplicateur pour détection de fuite (seuil_actuel * multiplier)
PEAK_MULTIPLIER = 1.2            # Multiplicateur pour labellisation des pics IA (120% de la moyenne)
PEAK_ALERT_PROBA = 75.0          # Probabilité minimale (%) pour l'alerte et le badge ÉLEVÉ
MUNICIPAL_CACHE_TTL_S = 300      # Durée de validité du cache d'agrégation municipale (secondes)

_MUNICIPAL_CACHE = {"ts": 0.0, "data": None}
_OOS_SKILL_CACHE = {}            # {(meter_id, 'YYYY-MM-DD'): float | None}
HORIZON_MODELS = ('RF_7J', 'RF_30J', 'RF_MOIS')

basedir = os.path.abspath(os.path.dirname(__file__))
instance_dir = os.path.join(basedir, 'instance')
if not os.path.exists(instance_dir):
    os.makedirs(instance_dir, exist_ok=True)
db_path = os.path.join(instance_dir, 'majismart.db')

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
app.config['SECRET_KEY'] = 'maji_smart_secret_key_goma_2026'

@app.context_processor
def inject_global_thresholds():
    return {
        'PEAK_ALERT_PROBA': PEAK_ALERT_PROBA,
        'TREND_PEAK_ALERT_PROBA': TREND_PEAK_ALERT_PROBA,
    }

# Clé secrète partagée pour l'authentification M2M de la passerelle IoT
# Doit être définie dans l'environnement serveur (ex. PythonAnywhere Web tab / .env)
GATEWAY_SECRET_KEY = os.environ.get('MAJISMART_GATEWAY_SECRET')
GATEWAY_WINDOW_SECONDS = 300  # Fenêtre de tolérance anti-rejeu (5 minutes)

db.init_app(app)

with app.app_context():
    db.create_all()
    try:
        # Migration douce : harmonisation du rôle administrateur vers 'Admin'
        updated_roles = Utilisateur.query.filter_by(role='REGIDESO').update({Utilisateur.role: 'Admin'})
        if updated_roles:
            db.session.commit()
        if Utilisateur.query.count() == 0 or Consommation.query.count() == 0:
            from seed_db import seed_database
            seed_database()
    except Exception as e:
        print(f"Auto-seed notification: {e}")

# --- UTILITAIRES JWT (RFC 7519 HS256) ---
def _b64url_encode(data_bytes):
    return base64.urlsafe_b64encode(data_bytes).rstrip(b'=').decode('ascii')

def _b64url_decode(data_str):
    padding = '=' * (-len(data_str) % 4)
    return base64.urlsafe_b64decode(data_str + padding)

def generate_jwt_token(user, expires_days=30):
    """Génère un jeton JWT signé HS256 conforme à la norme RFC 7519."""
    now_ts = int(time.time())
    exp_ts = now_ts + (expires_days * 86400)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "role": user.role,
        "iat": now_ts,
        "exp": exp_ts,
        "jti": uuid.uuid4().hex
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))
    signing_input = f"{header_b64}.{payload_b64}".encode('ascii')
    secret = app.config['SECRET_KEY'].encode('utf-8')
    sig_b64 = _b64url_encode(hmac.new(secret, signing_input, hashlib.sha256).digest())
    return f"{header_b64}.{payload_b64}.{sig_b64}"

def verify_jwt_token(token):
    """Vérifie la signature HS256 et l'expiration d'un jeton JWT. Retourne le payload ou None."""
    try:
        parts = token.split('.')
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode('ascii')
        secret = app.config['SECRET_KEY'].encode('utf-8')
        expected_sig = _b64url_encode(hmac.new(secret, signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(expected_sig, sig_b64):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode('utf-8'))
        if int(payload.get('exp', 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None

# --- DECORATEURS DE SECURITE / AUTHENTIFICATION ---
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            # Check Bearer JWT Token (pour API mobile)
            auth_header = request.headers.get('Authorization')
            if auth_header and auth_header.startswith("Bearer "):
                token = auth_header.split(" ", 1)[1].strip()
                payload = verify_jwt_token(token)
                if payload:
                    sess = UserSession.query.filter_by(token=token).first()
                    if sess and sess.expires_at > datetime.now():
                        request.user = sess.utilisateur
                        return f(*args, **kwargs)
            
            if request.path.startswith('/api/'):
                return jsonify({"status": "error", "message": "Non authentifié"}), 401
            return redirect(url_for('login_view'))
        return f(*args, **kwargs)
    return decorated_function

def role_required(roles):
    if isinstance(roles, str):
        roles = [roles]
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = getattr(request, 'user', None)
            role = session.get('user_role') or (user.role if user else None)
            
            if not role or role not in roles:
                if request.path.startswith('/api/'):
                    return jsonify({"status": "error", "message": "Accès refusé"}), 403
                abort(403)
            return f(*args, **kwargs)
        return decorated_function
    return decorator

# --- VÉRIFICATION DE LA SIGNATURE HMAC M2M POUR LA PASSERELLE ---
def verify_gateway_hmac():
    """
    Vérifie l'authenticité et l'intégrité de la requête transmise par la passerelle IoT.
    Contrôle :
      1. Configuration de la clé secrète serveur (Fail-closed si absente).
      2. Présence des en-têtes obligatoires (Timestamp, Nonce, Signature).
      3. Fenêtre de validité temporelle (5 minutes) contre le rejeu.
      4. Unicité du nonce dans la fenêtre temporelle (enregistrement SQLite atomique).
      5. Recalcul canonique HMAC-SHA256 et comparaison via hmac.compare_digest.
    """
    secret = os.environ.get('MAJISMART_GATEWAY_SECRET') or GATEWAY_SECRET_KEY
    if not secret:
        # Principe Fail-Closed : refus strict si le secret n'est pas configuré
        return False, ("Clé secrète de passerelle non configurée sur le serveur", 500)

    timestamp_hdr = request.headers.get('X-MajiSmart-Timestamp')
    nonce_hdr = request.headers.get('X-MajiSmart-Nonce')
    signature_hdr = request.headers.get('X-MajiSmart-Signature')

    if not timestamp_hdr or not nonce_hdr or not signature_hdr:
        return False, ("En-têtes d'authentification M2M manquants", 401)

    # 1. Validation de l'horodatage
    try:
        req_time = float(timestamp_hdr)
    except (ValueError, TypeError):
        return False, ("Format d'horodatage invalide", 400)

    now_ts = time.time()
    if abs(now_ts - req_time) > GATEWAY_WINDOW_SECONDS:
        return False, ("Requête expirée ou horodatage hors de la fenêtre autorisée (5 min)", 401)

    # 2. Validation du format du nonce (alphanumérique 16 à 64 caractères)
    if not re.match(r'^[A-Za-z0-9_-]{16,64}$', nonce_hdr):
        return False, ("Format de nonce non conforme", 400)

    # 3. Vérification de la signature HMAC-SHA256
    # Représentation canonique : METHOD\nPATH\nTIMESTAMP\nNONCE\nBODY
    body_bytes = request.get_data()  # Corps brut exact en octets
    canonical_string = f"{request.method}\n{request.path}\n{timestamp_hdr}\n{nonce_hdr}\n".encode('utf-8') + body_bytes

    expected_sig = hmac.new(secret.encode('utf-8'), canonical_string, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig.lower(), signature_hdr.strip().lower()):
        return False, ("Signature HMAC-SHA256 invalide ou corps altéré", 403)

    # 4. Protection anti-rejeu par persistance du nonce (atomique en base SQLite)
    try:
        # Nettoyage opportuniste des nonces obsolètes (> 2x la fenêtre de tolérance)
        cutoff = datetime.now() - timedelta(seconds=GATEWAY_WINDOW_SECONDS * 2)
        GatewayNonce.query.filter(GatewayNonce.created_at < cutoff).delete()

        # Insertion atomique du nonce (unicité garantie par contrainte UNIQUE en base)
        new_nonce = GatewayNonce(nonce=nonce_hdr, created_at=datetime.now())
        db.session.add(new_nonce)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return False, ("Nonce déjà utilisé (tentative de rejeu détectée)", 403)

    return True, None


def _upsert_prediction(compteur_id, modele, resultat, target_date, probabilite_pic, confiance_modele):
    """Insère ou met à jour la prévision pour (compteur_id, target_date jour, modele) sans doublon."""
    day_start = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0)
    day_end = datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59)
    now_dt = datetime.now()
    existing = Prediction.query.filter(
        Prediction.compteur_id == compteur_id,
        Prediction.modele == modele,
        Prediction.target_date >= day_start,
        Prediction.target_date <= day_end,
    ).first()
    if existing:
        existing.resultat = resultat
        existing.date_prediction = now_dt
        existing.target_date = day_start
        existing.probabilite_pic = probabilite_pic
        existing.confiance_modele = confiance_modele
    else:
        db.session.add(Prediction(
            compteur_id=compteur_id,
            modele=modele,
            resultat=resultat,
            date_prediction=now_dt,
            target_date=day_start,
            probabilite_pic=probabilite_pic,
            confiance_modele=confiance_modele,
        ))


def _create_peak_alert_if_needed(meter, probabilite_pic, target_date):
    """Crée une alerte et une notification si la probabilité de pic atteint PEAK_ALERT_PROBA."""
    if probabilite_pic >= PEAK_ALERT_PROBA and meter.utilisateur_id:
        day_start = datetime(datetime.now().year, datetime.now().month, datetime.now().day, 0, 0, 0)
        already = Alerte.query.filter(
            Alerte.compteur_id == meter.id,
            Alerte.type_alerte == "anomaly",
            Alerte.date_alerte >= day_start,
        ).first()
        if not already:
            alert_msg = f"Risque de pic de consommation élevé ({probabilite_pic}%) pour le {target_date.strftime('%d/%m/%Y')}."
            db.session.add(Alerte(compteur_id=meter.id, message=alert_msg, type_alerte="anomaly"))
            db.session.add(Notification(
                utilisateur_id=meter.utilisateur_id,
                titre="Alerte Pic de Consommation",
                message=alert_msg + " Nous vous suggérons d'optimiser vos usages demain.",
            ))
            return True
    return False


def _run_meter_prediction(meter, hist_df, model_type='RF'):
    """Exécute AIPredictor avec cache journalier pour la compétence hors échantillon et stocke J+1/7J/30J/MOIS."""
    today_key = (meter.id, datetime.now().strftime('%Y-%m-%d'))
    need_oos = today_key not in _OOS_SKILL_CACHE
    predictor = AIPredictor(peak_multiplier=PEAK_MULTIPLIER)
    results = predictor.predict(hist_df, compute_oos=need_oos)
    if need_oos:
        _OOS_SKILL_CACHE[today_key] = results['competence_hors_echantillon']
    else:
        results['competence_hors_echantillon'] = _OOS_SKILL_CACHE[today_key]

    if model_type == 'RL':
        valeur_prediction = results['pred_lin']
        nom_modele = "Régression linéaire"
    elif model_type == 'RLog':
        valeur_prediction = results['pred_rlog']
        nom_modele = "Régression logistique"
    else:
        valeur_prediction = results['pred_rf']
        nom_modele = "Random Forest"

    if model_type in ('RL', 'RF') and valeur_prediction > 0:
        meter.seuil_actuel = valeur_prediction

    target_date = datetime.now() + timedelta(days=1)
    _upsert_prediction(
        meter.id, nom_modele, valeur_prediction, target_date,
        results['probabilite_pic'], results['confiance_modele'],
    )
    _upsert_prediction(
        meter.id, "RF_7J", results['pred_total_7j'], target_date,
        results['probabilite_pic_tendance'], results['confiance_modele'],
    )
    _upsert_prediction(
        meter.id, "RF_30J", results['pred_total_30j'], target_date,
        results['probabilite_pic_tendance'], results['confiance_modele'],
    )

    # Prévision mensuelle indexée par (année, mois), en ignorant le mois en cours incomplet
    hist_df_m = hist_df.copy()
    ts_col = pd.to_datetime(hist_df_m['timestamp'])
    hist_df_m['year'] = ts_col.dt.year
    hist_df_m['month'] = ts_col.dt.month
    monthly_series = hist_df_m.groupby(['year', 'month'])['volume_journalier'].sum()
    pred_mois = AIPredictor.predict_next_month(monthly_series)
    _upsert_prediction(
        meter.id, "RF_MOIS", pred_mois, target_date,
        results['probabilite_pic_tendance'], results['confiance_modele'],
    )
    results['pred_mois_suivant'] = pred_mois
    return results, nom_modele, valeur_prediction, target_date


# --- AUTOMATIC DAILY PREDICTION JOB (MIDNIGHT) ---
def run_daily_predictions():
    """Exécute les prédictions automatiques quotidiennes (compteurs individuels)."""
    processed_meters = 0
    alerts_created = 0
    with app.app_context():
        active_meters = Compteur.query.filter_by(mode_ia=True, etat="active").all()
        for meter in active_meters:
            if not meter.utilisateur_id:
                continue

            historique = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.asc()).all()
            if historique:
                hist_list = [{'timestamp': c.date_mesure, 'volume_journalier': c.volume} for c in historique]
                hist_df = pd.DataFrame(hist_list)
                results, _, pred_volume, target_date = _run_meter_prediction(meter, hist_df, model_type='RF')
                if pred_volume > 0:
                    processed_meters += 1
                    if _create_peak_alert_if_needed(meter, results['probabilite_pic'], target_date):
                        alerts_created += 1

        db.session.commit()
    return processed_meters, alerts_created

def midnight_job():
    # Attendre le démarrage du serveur
    time.sleep(5)
    while True:
        now = datetime.now()
        next_mid = datetime(now.year, now.month, now.day) + timedelta(days=1)
        sleep_s = (next_mid - now).total_seconds()
        time.sleep(sleep_s)

        try:
            run_daily_predictions()
        except Exception as e:
            print(f"Erreur dans le job de minuit: {e}")

# Lancement du thread uniquement hors environnement WSGI/uWSGI (sur PythonAnywhere, utiliser run_midnight_predictions.py en Scheduled Task)
if os.environ.get('MAJISMART_DISABLE_BG_THREAD') != '1' and 'uwsgi' not in os.environ.get('SERVER_SOFTWARE', '').lower():
    threading.Thread(target=midnight_job, daemon=True).start()

# --- ROUTES GENERALES ---

@app.route('/')
def index():
    if 'user_id' in session:
        if session.get('user_role') == 'Admin':
            return redirect(url_for('supervision_clients'))
        return redirect(url_for('client_home'))
    return redirect(url_for('login_view'))

# --- AUTHENTIFICATION ---

@app.route('/login', methods=['GET', 'POST'])
def login_view():
    if request.method == 'POST':
        email = request.form.get('login_input').strip()  # Connexion par email pour Admin
        password = request.form.get('password').strip()
        
        user = Utilisateur.query.filter_by(email=email).first()
        if user and check_password_hash(user.mot_de_passe, password):
            if not user.is_active:
                flash("Votre compte est désactivé. Veuillez contacter la REGIDESO.", "danger")
                return render_template('login.html')
            
            session['user_id'] = user.id
            session['username'] = user.nom
            session['user_role'] = user.role
            
            if user.role == 'Admin':
                return redirect(url_for('supervision_clients'))
            else:
                return redirect(url_for('client_home'))
        else:
            flash("Identifiants incorrects.", "danger")
            
    return render_template('login.html')

@app.route('/client/login', methods=['GET', 'POST'])
def client_login_view():
    if request.method == 'POST':
        meter_id = request.form.get('meter_id', '').strip()
        password = request.form.get('password', '').strip()
        
        meter = Compteur.query.get(meter_id)
        if meter and meter.utilisateur:
            user = meter.utilisateur
            if check_password_hash(user.mot_de_passe, password):
                if not user.is_active:
                    flash("Votre compte est désactivé. Veuillez contacter la REGIDESO.", "danger")
                    return render_template('login_client.html')
                
                session['user_id'] = user.id
                session['username'] = user.nom
                session['user_role'] = user.role
                return redirect(url_for('client_home'))
                
        flash("Identifiants ou ID Compteur incorrects.", "danger")
        
    return render_template('login_client.html')

@app.route('/logout')
def logout_view():
    session.clear()
    flash("Vous avez été déconnecté.", "info")
    return redirect(url_for('login_view'))

# --- INTERFACE ADMIN / REGIDESO (SUPERVISION, AGREGATION MUNICIPALE & RAPPORTS) ---

def compute_municipal_aggregation():
    """
    Agrège les consommations journalières de tous les compteurs pour produire
    les statistiques et prévisions à l'échelle municipale (avec cache mémoire TTL).
    """
    now_ts = time.time()
    if _MUNICIPAL_CACHE["data"] is not None and (now_ts - _MUNICIPAL_CACHE["ts"]) < MUNICIPAL_CACHE_TTL_S:
        return _MUNICIPAL_CACHE["data"]

    daily_rows = db.session.query(
        db.func.date(Consommation.date_mesure).label('jour'),
        db.func.sum(Consommation.volume).label('total_jour')
    ).group_by(db.func.date(Consommation.date_mesure)).order_by('jour').all()

    total_conso = sum(r.total_jour for r in daily_rows) if daily_rows else 0.0
    nb_jours = len(daily_rows)
    moyenne_journaliere = round(total_conso / nb_jours, 2) if nb_jours > 0 else 0.0
    dernier_jour_vol = round(daily_rows[-1].total_jour, 2) if daily_rows else 0.0
    dernier_jour_date = str(daily_rows[-1].jour) if daily_rows else None

    pred_rf = 0.0
    pred_lin = 0.0
    probabilite_pic = 0.0
    confiance_modele = 0.0

    if daily_rows:
        agg_df = pd.DataFrame([
            {'timestamp': pd.to_datetime(r.jour), 'volume_journalier': float(r.total_jour)}
            for r in daily_rows
        ])
        predictor = AIPredictor(peak_multiplier=PEAK_MULTIPLIER)
        res = predictor.predict(agg_df, compute_oos=False)
        pred_rf = res['pred_rf']
        pred_lin = res['pred_lin']
        probabilite_pic = res['probabilite_pic']
        confiance_modele = res['confiance_modele']

    nb_compteurs_actifs = Compteur.query.filter_by(etat='active').count()
    nb_abonnes = Utilisateur.query.filter_by(role='client').count()

    result = {
        'total_conso': round(total_conso, 2),
        'nb_jours': nb_jours,
        'moyenne_journaliere': moyenne_journaliere,
        'dernier_jour_vol': dernier_jour_vol,
        'dernier_jour_date': dernier_jour_date,
        'pred_rf': pred_rf,
        'pred_lin': pred_lin,
        'probabilite_pic': probabilite_pic,
        'confiance_modele': confiance_modele,
        'nb_compteurs_actifs': nb_compteurs_actifs,
        'nb_abonnes': nb_abonnes
    }
    _MUNICIPAL_CACHE["ts"] = now_ts
    _MUNICIPAL_CACHE["data"] = result
    return result

def build_decorated_clients(clients_list):
    """Construit la liste enrichie des clients avec état compteur, anomalies et dernière prévision."""
    decorated_clients = []
    for c in clients_list:
        meter = c.compteurs[0] if c.compteurs else None
        anomalies = []
        last_sync = None
        last_vol = 0.0
        latest_pred = None

        if meter:
            latest_record = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.desc()).first()
            latest_pred = Prediction.query.filter(
                Prediction.compteur_id == meter.id,
                ~Prediction.modele.in_(HORIZON_MODELS),
            ).order_by(Prediction.date_prediction.desc()).first()
            if latest_record:
                last_sync = latest_record.date_mesure
                last_vol = latest_record.volume

                if datetime.now() - latest_record.date_mesure > timedelta(hours=24):
                    anomalies.append("Absence de données (24h+)")

                if latest_record.volume > meter.seuil_actuel:
                    anomalies.append("Dépassement de seuil")

                recent_conso = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.desc()).limit(7).all()
                if len(recent_conso) > 1:
                    avg_recent = sum(rc.volume for rc in recent_conso[1:]) / (len(recent_conso) - 1)
                    if avg_recent > 0 and latest_record.volume > 1.5 * avg_recent:
                        anomalies.append("Consommation inhabituelle")
            else:
                anomalies.append("Aucune donnée")
        else:
            anomalies.append("Aucun compteur lié")

        decorated_clients.append({
            'user': c,
            'meter': meter,
            'anomalies': anomalies,
            'last_sync': last_sync,
            'last_vol': last_vol,
            'latest_pred': latest_pred
        })
    return decorated_clients

@app.route('/dashboard')
@login_required
@role_required('Admin')
def supervision_dashboard():
    return redirect(url_for('supervision_clients'))

@app.route('/clients')
@login_required
@role_required('Admin')
def supervision_clients():
    query_search = request.args.get('search', '').strip()
    
    clients_query = Utilisateur.query.filter_by(role='client')
    if query_search:
        clients_query = clients_query.filter((Utilisateur.nom.like(f"%{query_search}%")) | (Utilisateur.email.like(f"%{query_search}%")))
    
    clients_list = clients_query.all()
    compteurs_libres = Compteur.query.filter_by(utilisateur_id=None).all()
    tous_compteurs = Compteur.query.all()
    
    municipal_stats = compute_municipal_aggregation()
    decorated_clients = build_decorated_clients(clients_list)
        
    return render_template(
        'supervision_clients.html',
        clients=decorated_clients,
        search=query_search,
        conso_total=municipal_stats['total_conso'],
        municipal_stats=municipal_stats,
        compteurs_libres=compteurs_libres,
        tous_compteurs=tous_compteurs
    )

@app.route('/reports/export')
@login_required
@role_required('Admin')
def export_report():
    """Exporte un rapport normalisé de supervision et d'agrégation municipale en CSV ou PDF."""
    fmt = request.args.get('format', 'pdf').lower().strip()
    if fmt not in ('csv', 'pdf'):
        return jsonify({"status": "error", "message": "Format non supporté. Utilisez 'csv' ou 'pdf'."}), 400

    municipal_stats = compute_municipal_aggregation()
    clients_list = Utilisateur.query.filter_by(role='client').all()
    decorated_clients = build_decorated_clients(clients_list)
    generated_at = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    file_stamp = datetime.now().strftime('%Y%m%d_%H%M%S')

    if fmt == 'csv':
        output = io.StringIO()
        writer = csv.writer(output, delimiter=';')
        writer.writerow(["RAPPORT NORMALISE MAJISMART - SUPERVISION ET AGREGATION MUNICIPALE"])
        writer.writerow(["Date de generation", generated_at])
        writer.writerow(["Operateur", "REGIDESO Goma"])
        writer.writerow([])
        writer.writerow(["SYNTHESE MUNICIPALE AGREGE"])
        writer.writerow(["Indicateur", "Valeur"])
        writer.writerow(["Abonnes enregistres", municipal_stats['nb_abonnes']])
        writer.writerow(["Compteurs actifs", municipal_stats['nb_compteurs_actifs']])
        writer.writerow(["Consommation totale consolidee (L)", municipal_stats['total_conso']])
        writer.writerow(["Moyenne journaliere municipale (L)", municipal_stats['moyenne_journaliere']])
        writer.writerow(["Prevision municipale J+1 Random Forest (L)", municipal_stats['pred_rf']])
        writer.writerow(["Tendance municipale Regression Lineaire (L)", municipal_stats['pred_lin']])
        writer.writerow(["Probabilite de pic municipal (%)", municipal_stats['probabilite_pic']])
        writer.writerow(["Indice de confiance R2 (%)", municipal_stats['confiance_modele']])
        writer.writerow([])
        writer.writerow(["DETAIL DES ABONNES ET COMPTEURS"])
        writer.writerow([
            "ID", "Nom", "Email", "Statut", "Compteur", "Dernier releve",
            "Volume (L)", "Seuil (L)", "Prevision IA (L)", "Anomalies"
        ])
        for item in decorated_clients:
            u = item['user']
            m = item['meter']
            p = item['latest_pred']
            writer.writerow([
                u.id,
                u.nom,
                u.email,
                "Actif" if u.is_active else "Desactive",
                m.id if m else "Aucun",
                item['last_sync'].strftime('%d/%m/%Y %H:%M') if item['last_sync'] else "N/A",
                round(item['last_vol'], 2),
                round(m.seuil_actuel, 2) if m else 0.0,
                round(p.resultat, 2) if p else "N/A",
                ", ".join(item['anomalies']) if item['anomalies'] else "Normal"
            ])

        csv_bytes = output.getvalue().encode('utf-8-sig')
        return Response(
            csv_bytes,
            mimetype='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename=rapport_majismart_{file_stamp}.csv'}
        )

    # Export PDF normalisé via ReportLab
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=36,
        leftMargin=36,
        topMargin=40,
        bottomMargin=36
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('MajiTitle', parent=styles['Heading1'], fontSize=15, textColor=colors.HexColor('#0f172a'), spaceAfter=4)
    subtitle_style = ParagraphStyle('MajiSub', parent=styles['Normal'], fontSize=9, textColor=colors.HexColor('#475569'), spaceAfter=14)
    section_style = ParagraphStyle('MajiSec', parent=styles['Heading2'], fontSize=11, textColor=colors.HexColor('#0284c7'), spaceBefore=10, spaceAfter=6)
    cell_style = ParagraphStyle('MajiCell', parent=styles['Normal'], fontSize=8, leading=10)

    elements = []
    elements.append(Paragraph("RAPPORT NORMALISE DE SUPERVISION - MAJISMART", title_style))
    elements.append(Paragraph(f"Operateur : REGIDESO Goma | Date d'edition : {generated_at}", subtitle_style))

    elements.append(Paragraph("1. Agregation municipale et prevision globale de la demande", section_style))
    summary_data = [
        ["Indicateur municipal", "Valeur"],
        ["Nombre d'abonnes enregistres", str(municipal_stats['nb_abonnes'])],
        ["Nombre de compteurs actifs", str(municipal_stats['nb_compteurs_actifs'])],
        ["Consommation totale consolidee", f"{municipal_stats['total_conso']} L"],
        ["Moyenne journaliere agregee", f"{municipal_stats['moyenne_journaliere']} L/jour ({municipal_stats['nb_jours']} jours)"],
        ["Prevision municipale J+1 (Random Forest)", f"{municipal_stats['pred_rf']} L"],
        ["Tendance municipale (Regression Lineaire)", f"{municipal_stats['pred_lin']} L"],
        ["Probabilite de pic municipal / Confiance R2", f"{municipal_stats['probabilite_pic']}% / {municipal_stats['confiance_modele']}%"]
    ]
    summary_table = Table(summary_data, colWidths=[260, 260])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f172a')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('PADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.append(summary_table)
    elements.append(Spacer(1, 14))

    elements.append(Paragraph("2. Etat individuel des abonnes et compteurs", section_style))
    client_rows = [["ID", "Abonne", "Compteur", "Statut", "Dernier vol.", "Seuil", "Prevision", "Anomalies"]]
    for item in decorated_clients:
        u = item['user']
        m = item['meter']
        p = item['latest_pred']
        anom_str = ", ".join(item['anomalies']) if item['anomalies'] else "Normal"
        client_rows.append([
            str(u.id),
            Paragraph(u.nom, cell_style),
            m.id if m else "Aucun",
            "Actif" if u.is_active else "Inactif",
            f"{round(item['last_vol'], 2)} L",
            f"{round(m.seuil_actuel, 1)} L" if m else "-",
            f"{round(p.resultat, 1)} L" if p else "-",
            Paragraph(anom_str, cell_style)
        ])

    clients_table = Table(client_rows, colWidths=[25, 95, 80, 42, 60, 50, 55, 113])
    clients_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0284c7')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('PADDING', (0, 0), (-1, -1), 5),
    ]))
    elements.append(clients_table)

    doc.build(elements)
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"rapport_majismart_{file_stamp}.pdf",
        mimetype='application/pdf'
    )

@app.route('/clients/create', methods=['POST'])
@login_required
@role_required('Admin')
def create_client():
    nom = request.form.get('nom').strip()
    email = request.form.get('email').strip()
    password = request.form.get('password').strip()
    meter_id = request.form.get('meter_id').strip()
    
    if Utilisateur.query.filter_by(email=email).first():
        flash("Cet e-mail est déjà utilisé.", "danger")
        return redirect(url_for('supervision_clients'))
        
    meter = None
    if meter_id:
        meter = Compteur.query.filter_by(id=meter_id).first()
        if not meter:
            # Création automatique du compteur s'il n'existe pas encore
            meter = Compteur(id=meter_id, seuil_actuel=DEFAULT_SEUIL, etat="active")
            db.session.add(meter)
            db.session.flush()
        elif meter.utilisateur_id is not None:
            flash("Ce compteur est déjà attribué.", "danger")
            return redirect(url_for('supervision_clients'))
            
    new_user = Utilisateur(
        nom=nom,
        email=email,
        mot_de_passe=generate_password_hash(password),
        role="client",
        is_active=True
    )
    db.session.add(new_user)
    db.session.flush()
    
    if meter:
        meter.utilisateur_id = new_user.id
        
    db.session.commit()
    flash(f"Compte client de {nom} créé avec succès.", "success")
    return redirect(url_for('supervision_clients'))

@app.route('/client/<int:id>/edit', methods=['POST'])
@login_required
@role_required('Admin')
def edit_client(id):
    user = Utilisateur.query.get_or_404(id)
    nom = request.form.get('nom').strip()
    email = request.form.get('email').strip()
    meter_id = request.form.get('meter_id').strip()
    
    existing = Utilisateur.query.filter_by(email=email).first()
    if existing and existing.id != user.id:
        flash("Cet e-mail est déjà utilisé par un autre utilisateur.", "danger")
        return redirect(url_for('supervision_clients'))
        
    user.nom = nom
    user.email = email
    
    # Dissocier les anciens compteurs
    for m in user.compteurs:
        m.utilisateur_id = None
        
    if meter_id:
        meter = Compteur.query.filter_by(id=meter_id).first()
        if not meter:
            meter = Compteur(id=meter_id, utilisateur_id=user.id, seuil_actuel=DEFAULT_SEUIL, etat="active")
            db.session.add(meter)
        else:
            meter.utilisateur_id = user.id
            
    db.session.commit()
    flash("Informations client modifiées avec succès.", "success")
    return redirect(url_for('supervision_clients'))

@app.route('/client/<int:id>/toggle', methods=['POST'])
@login_required
@role_required('Admin')
def toggle_client(id):
    user = Utilisateur.query.get_or_404(id)
    user.is_active = not user.is_active
    db.session.commit()
    status_str = "activé" if user.is_active else "désactivé"
    flash(f"Compte de {user.nom} {status_str} avec succès.", "success")
    return redirect(url_for('supervision_clients'))

@app.route('/client/<int:id>')
@login_required
@role_required('Admin')
def supervision_client_detail(id):
    user = Utilisateur.query.get_or_404(id)
    meter = user.compteurs[0] if user.compteurs else None
    
    consumptions = []
    predictions = []
    alerts = []
    anomalies_dyn = []
    
    if meter:
        consumptions = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.desc()).limit(30).all()
        predictions = Prediction.query.filter(
            Prediction.compteur_id == meter.id,
            ~Prediction.modele.in_(HORIZON_MODELS),
        ).order_by(Prediction.date_prediction.desc()).limit(15).all()
        alerts = Alerte.query.filter_by(compteur_id=meter.id).order_by(Alerte.date_alerte.desc()).all()
        
        # Calculer anomalies dynamiques pour l'affichage en haut
        latest_record = consumptions[0] if consumptions else None
        if latest_record:
            if datetime.now() - latest_record.date_mesure > timedelta(hours=24):
                anomalies_dyn.append("Absence de synchronisation depuis plus de 24 heures.")
            if latest_record.volume > meter.seuil_actuel:
                anomalies_dyn.append(f"Dépassement de seuil détecté : {latest_record.volume}L réels vs {meter.seuil_actuel:.1f}L attendus.")
            if len(consumptions) > 1:
                avg_recent = sum(c.volume for c in consumptions[1:8]) / min(7, len(consumptions)-1)
                if avg_recent > 0 and latest_record.volume > 1.5 * avg_recent:
                    anomalies_dyn.append(f"Consommation inhabituelle détectée ({latest_record.volume}L vs moyenne mobile de {avg_recent:.1f}L).")
        else:
            anomalies_dyn.append("Aucune donnée de consommation reçue de ce compteur.")
            
    return render_template(
        'supervision_client_detail.html',
        client=user,
        meter=meter,
        consumptions=consumptions,
        predictions=predictions,
        alerts=alerts,
        anomalies_dyn=anomalies_dyn
    )

# --- INTERFACE CLIENT / ABONNÉ ---

@app.route('/home')
@login_required
@role_required('client')
def client_home():
    user = Utilisateur.query.get(session['user_id'])
    meter = user.compteurs[0] if user.compteurs else None
    
    logs = []
    last_conso = 0.0
    seuil = DEFAULT_SEUIL
    alerts = []
    notifications = []
    anomalies_dyn = []
    latest_pred = None
    
    if meter:
        latest_pred = Prediction.query.filter(
            Prediction.compteur_id == meter.id,
            ~Prediction.modele.in_(['RF_7J', 'RF_30J', 'RF_MOIS'])
        ).order_by(Prediction.date_prediction.desc()).first()
        pred_7j = Prediction.query.filter_by(compteur_id=meter.id, modele='RF_7J').order_by(Prediction.date_prediction.desc()).first()
        pred_30j = Prediction.query.filter_by(compteur_id=meter.id, modele='RF_30J').order_by(Prediction.date_prediction.desc()).first()
        pred_mois = Prediction.query.filter_by(compteur_id=meter.id, modele='RF_MOIS').order_by(Prediction.date_prediction.desc()).first()
        oos_skill = _OOS_SKILL_CACHE.get((meter.id, datetime.now().strftime('%Y-%m-%d')))
        logs = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.desc()).limit(15).all()
        last_rec = logs[0] if logs else None
        last_conso = last_rec.volume if last_rec else 0.0
        seuil = meter.seuil_actuel
        
        # --- EXTENSION NON ESSENTIELLE : Historique Alertes & Notifications ---
        alerts = Alerte.query.filter_by(compteur_id=meter.id, est_lue=False).all()
        notifications = Notification.query.filter_by(utilisateur_id=user.id).order_by(Notification.date_envoi.desc()).limit(5).all()
        
        if last_rec:
            if last_rec.volume > seuil:
                anomalies_dyn.append(f"Vous avez dépassé votre seuil recommandé ({seuil:.1f} L) avec une consommation de {last_rec.volume} L.")
            if len(logs) > 1:
                avg = sum(l.volume for l in logs[1:8]) / min(7, len(logs)-1)
                if avg > 0 and last_rec.volume > 1.5 * avg:
                    anomalies_dyn.append("Débit anormalement élevé détecté par rapport à vos habitudes récentes.")
        else:
            anomalies_dyn.append("Aucune donnée reçue pour votre compteur d'eau.")
    else:
        pred_7j = None
        pred_30j = None
        pred_mois = None
        oos_skill = None
            
    return render_template(
        'client_home.html',
        client=user,
        meter=meter,
        logs=logs,
        last_conso=last_conso,
        seuil=seuil,
        alerts=alerts,
        notifications=notifications,
        anomalies_dyn=anomalies_dyn,
        latest_pred=latest_pred,
        pred_7j=pred_7j,
        pred_30j=pred_30j,
        pred_mois=pred_mois,
        oos_skill=oos_skill
    )

@app.route('/consumption')
@login_required
@role_required('client')
def client_consumption():
    return redirect(url_for('client_home') + '#historique')

@app.route('/prediction')
@login_required
@role_required('client')
def client_prediction():
    return redirect(url_for('client_home') + '#prevision')

@app.route('/profile', methods=['GET', 'POST'])
@login_required
@role_required('client')
def client_profile():
    return redirect(url_for('client_home') + '#profil')

# --- GUIDE D'UTILISATION (Remplacement du simulateur IoT) ---

@app.route('/guide')
@login_required
def guide():
    user = Utilisateur.query.get(session.get('user_id'))
    return render_template('guide.html', user=user)

@app.route('/mobile_simulator')
def mobile_simulator():
    return redirect(url_for('guide'))

# --- API ENDPOINTS ---

# 1. API Synchronisation Compteur (Passerelle IoT / Télérelève Sécurisée M2M)
@app.route('/api/sync', methods=['POST'])
def sync():
    # --- CONTRÔLE D'AUTHENTICITÉ ET D'INTÉGRITÉ M2M (HMAC-SHA256 & ANTI-REJEU) ---
    is_valid, err_info = verify_gateway_hmac()
    if not is_valid:
        err_msg, status_code = err_info
        return Response(f"ERROR;{err_msg}", mimetype='text/plain', status=status_code)

    try:
        raw_data = request.get_data(as_text=True).strip()
        data = None
        date_raw = None
        meter_id = None
        volume_raw = None
        is_delta = False

        if raw_data and ';' in raw_data and not raw_data.lstrip().startswith('{'):
            parts = raw_data.split(';')
            meter_id = parts[0].strip() if len(parts) > 0 else None
            volume_raw = parts[1].strip() if len(parts) > 1 else None
            if len(parts) > 2:
                # Si le format texte inclut une date/timestamp optionnel
                date_raw = parts[2].strip()
        else:
            data = request.get_json(silent=True)
            if data and isinstance(data, dict):
                meter_id = data.get('meter_id')
                if data.get('delta') is not None:
                    volume_raw = data.get('delta')
                    is_delta = True
                else:
                    volume_raw = data.get('volume') if data.get('volume') is not None else data.get('consommation')
                    is_delta = str(data.get('mode', '')).lower() == 'delta'
                date_raw = data.get('timestamp') or data.get('date')
            else:
                data = request.values
                if data:
                    meter_id = data.get('meter_id')
                    if data.get('delta') is not None:
                        volume_raw = data.get('delta')
                        is_delta = True
                    else:
                        volume_raw = data.get('volume') if data.get('volume') is not None else data.get('consommation')
                        is_delta = str(data.get('mode', '')).lower() == 'delta'
                    date_raw = data.get('timestamp') or data.get('date')

        # --- VALIDATION STRICTE DU COMPTEUR ET DU FORMAT DU MESSAGE ---
        if not meter_id or not isinstance(meter_id, str) or not meter_id.strip():
            return Response("ERROR;Identifiant compteur (meter_id) manquant ou invalide", mimetype='text/plain', status=400)
        meter_id = meter_id.strip()

        # Validation stricte du volume (numérique et non-négatif)
        if volume_raw is None or str(volume_raw).strip() == '':
            return Response("ERROR;Volume de consommation manquant", mimetype='text/plain', status=400)

        try:
            valeur_volume = float(volume_raw)
        except (ValueError, TypeError):
            return Response("ERROR;Volume non numérique", mimetype='text/plain', status=400)

        if valeur_volume < 0.0:
            return Response("ERROR;Volume négatif interdit", mimetype='text/plain', status=400)

        meter = Compteur.query.filter_by(id=meter_id).first()
        if not meter:
            # Création automatique du compteur s'il n'existe pas
            meter = Compteur(id=meter_id, seuil_actuel=DEFAULT_SEUIL, instruction="ON", mode_ia=True)
            db.session.add(meter)
            db.session.commit()

        # --- GESTION CUMULATIVE JOURNALIÈRE (Cycle 00h00 - 23h59) ---
        # Date de la consommation (date spécifiée ou date du jour courant)
        date_mesure = datetime.now()
        if date_raw:
            try:
                date_mesure = pd.to_datetime(date_raw).to_pydatetime()
            except Exception:
                return Response("ERROR;Format de date/timestamp invalide", mimetype='text/plain', status=400)

        start_of_day = datetime(date_mesure.year, date_mesure.month, date_mesure.day, 0, 0, 0)
        end_of_day = datetime(date_mesure.year, date_mesure.month, date_mesure.day, 23, 59, 59)

        # Recherche de la consommation de la journée de cette mesure
        conso_jour = Consommation.query.filter(
            Consommation.compteur_id == meter_id,
            Consommation.date_mesure >= start_of_day,
            Consommation.date_mesure <= end_of_day
        ).order_by(Consommation.date_mesure.desc()).first()

        if valeur_volume >= 0.0:
            if conso_jour:
                # La ligne de cette journée existe déjà
                ancien_vol = conso_jour.volume
                if is_delta:
                    conso_jour.volume = round(ancien_vol + valeur_volume, 4)
                elif valeur_volume >= ancien_vol:
                    conso_jour.volume = valeur_volume
                else:
                    # Cas rare de redémarrage matériel dans la journée sans NVS : on additionne
                    conso_jour.volume = round(ancien_vol + valeur_volume, 4)
                conso_jour.date_mesure = date_mesure
                volume_jour_total = conso_jour.volume
            else:
                # Aucune ligne pour la journée de cette consommation : création de la ligne de cette journée
                new_entry = Consommation(compteur_id=meter_id, volume=round(valeur_volume, 4), date_mesure=date_mesure)
                db.session.add(new_entry)
                volume_jour_total = new_entry.volume

            # Détection dépassement de seuil journalier recommandé (basé sur le total cumulé du jour)
            if meter.seuil_actuel > 0 and volume_jour_total > meter.seuil_actuel:
                alerte_seuil = Alerte.query.filter(
                    Alerte.compteur_id == meter.id,
                    Alerte.type_alerte == "overconsumption",
                    Alerte.date_alerte >= start_of_day
                ).first()
                if not alerte_seuil and meter.utilisateur_id:
                    alert_msg = f"Dépassement du seuil journalier ({meter.seuil_actuel:.1f} L) : {volume_jour_total:.1f} L cumulés aujourd'hui."
                    alert = Alerte(compteur_id=meter.id, message=alert_msg, type_alerte="overconsumption")
                    notif = Notification(
                        utilisateur_id=meter.utilisateur_id,
                        titre="Seuil Journalier Dépassé",
                        message=alert_msg + " Pensez à modérer vos consommations aujourd'hui."
                    )
                    db.session.add_all([alert, notif])

            # Détection de débit excessif suspecté de fuite (basé sur le total cumulé du jour)
            if meter.seuil_actuel > 0 and volume_jour_total > (meter.seuil_actuel * LEAK_MULTIPLIER):
                alerte_fuite = Alerte.query.filter(
                    Alerte.compteur_id == meter.id,
                    Alerte.type_alerte == "leak",
                    Alerte.date_alerte >= start_of_day
                ).first()
                if not alerte_fuite and meter.utilisateur_id:
                    alert_msg = f"Détection de débit excessif suspecté de fuite : {volume_jour_total:.1f} L aujourd'hui (seuil critique {meter.seuil_actuel * LEAK_MULTIPLIER:.1f} L)."
                    alert = Alerte(compteur_id=meter.id, message=alert_msg, type_alerte="leak")
                    notif = Notification(
                        utilisateur_id=meter.utilisateur_id,
                        titre="Alerte Fuite d'Eau !",
                        message=alert_msg + " Veuillez inspecter vos robinets et canalisations."
                    )
                    db.session.add_all([alert, notif])

            db.session.commit()

        instruction_to_send = meter.instruction or "ON"
        if instruction_to_send == "RESET_CONSO":
            # Instruction ponctuelle : on la remet à ON après prise en compte pour éviter des resets infinis
            meter.instruction = "ON"
            db.session.commit()

        seuil = meter.seuil_actuel
        return Response(f"{instruction_to_send};{seuil}", mimetype='text/plain')
    except Exception as e:
        db.session.rollback()
        return Response(f"ERROR;{str(e)}", mimetype='text/plain', status=500)

# 2. Exécution IA forcée par modèle pour un client
@app.route('/run_ai', methods=['POST'])
@login_required
@role_required('Admin')
def run_ai():
    meter_id = request.form.get('meter_id')
    model_type = request.form.get('model_type', 'RF') # RL, RLog, RF (défaut RF suite à suppression hybride)
    
    meter = Compteur.query.filter_by(id=meter_id).first()
    if not meter:
        return jsonify({"status": "error", "message": "Compteur non valide."}), 400
        
    historique = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.asc()).all()
    if not historique:
        return jsonify({
            "volume_predit": 0.0, "probabilite_pic": 0.0, "confiance_modele": 0.0, 
            "status": "success", "message": "Aucune donnée de consommation historique."
        })

    hist_list = [{'timestamp': c.date_mesure, 'volume_journalier': c.volume} for c in historique]
    hist_df = pd.DataFrame(hist_list)

    results, nom_modele, valeur_prediction, target_date = _run_meter_prediction(meter, hist_df, model_type=model_type)
    _create_peak_alert_if_needed(meter, results['probabilite_pic'], target_date)
    db.session.commit()
    
    return jsonify({
        "status": "success",
        "modele": nom_modele,
        "resultat": valeur_prediction,
        "volume_predit": results['pred_rf'],
        "probabilite_pic": results['probabilite_pic'],
        "probabilite_pic_tendance": results['probabilite_pic_tendance'],
        "confiance_modele": results['confiance_modele'],
        "r2_apprentissage": results['r2_apprentissage'],
        "competence_hors_echantillon": results['competence_hors_echantillon'],
        "pred_total_7j": results['pred_total_7j'],
        "pred_total_30j": results['pred_total_30j'],
        "pred_mois_suivant": results['pred_mois_suivant']
    })

# 3. Importation de fichiers
@app.route('/upload_txt', methods=['POST'])
@login_required
@role_required('Admin')
def upload_txt():
    if 'file' not in request.files:
        return jsonify({"status": "error", "message": "Aucun fichier"}), 400
    
    file = request.files['file']
    meter_id = request.form.get('meter_id', 'REG-GOMA-001')
    
    if file.filename == '':
        return jsonify({"status": "error", "message": "Aucun fichier sélectionné"}), 400

    try:
        annee = int(request.form.get('annee', 2026))
    except:
        annee = 2026

    type_import = request.form.get('type_import', 'year')
    content = file.read().decode('utf-8')
    lignes = [l.strip() for l in content.strip().split('\n') if l.strip()]

    if not lignes:
        return jsonify({"status": "error", "message": "Fichier texte vide"}), 400

    def get_val(line):
        import re
        val_str = line.split(':')[1] if ':' in line else line
        nums = re.findall(r"[-+]?\d*\.\d+|\d+", val_str)
        if nums:
            return float(nums[0])
        return 0.0

    if type_import == 'year':
        start_date = datetime(annee, 1, 1)
        end_date = datetime(annee, 12, 31, 23, 59, 59)
        Consommation.query.filter(Consommation.compteur_id == meter_id, Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date).delete()

        for index_mois, ligne in enumerate(lignes):
            if index_mois >= 12: break
            mois_num = index_mois + 1
            vol_mois = get_val(ligne)
            if vol_mois > 0:
                df_mois = decouper_conso_mensuelle(vol_mois, annee, mois_num)
                for _, row in df_mois.iterrows():
                    entry = Consommation(compteur_id=meter_id, volume=row['volume_journalier'], date_mesure=row['timestamp'])
                    db.session.add(entry)
                    
        db.session.commit()
        return jsonify({"status": "success", "message": f"Importation réussie et données de {annee} écrasées pour {meter_id}."})

    elif type_import == 'month':
        try:
            mois_cible = int(request.form.get('mois', 1))
        except:
            mois_cible = 1

        nb_jours_mois = calendar.monthrange(annee, mois_cible)[1]
        start_date = datetime(annee, mois_cible, 1)
        end_date = datetime(annee, mois_cible, nb_jours_mois, 23, 59, 59)
        Consommation.query.filter(Consommation.compteur_id == meter_id, Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date).delete()

        vol_mois = get_val(lignes[0])
        if vol_mois > 0:
            df_mois = decouper_conso_mensuelle(vol_mois, annee, mois_cible)
            for _, row in df_mois.iterrows():
                entry = Consommation(compteur_id=meter_id, volume=row['volume_journalier'], date_mesure=row['timestamp'])
                db.session.add(entry)
                
        db.session.commit()
        return jsonify({"status": "success", "message": f"Import réussie pour le mois {mois_cible}/{annee} sur {meter_id}."})

    elif type_import == 'auto':
        import re
        parsed_entries = []
        for line in lignes:
            date_match = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", line)
            if date_match:
                day = int(date_match.group(1))
                month = int(date_match.group(2))
                year = int(date_match.group(3))
                line_without_date = line[:date_match.start()] + line[date_match.end():]
                nums = re.findall(r"[-+]?\d*\.\d+|\d+", line_without_date)
                if nums:
                    val = float(nums[0])
                    try:
                        dt = datetime(year, month, day)
                        parsed_entries.append((dt, val))
                    except ValueError:
                        continue
                        
        if not parsed_entries:
            return jsonify({"status": "error", "message": "Aucune donnée valide trouvée au format Date (JJ/MM/AAAA) et Volume."}), 400

        from collections import defaultdict
        grouped = defaultdict(list)
        for dt, val in parsed_entries:
            grouped[(dt.year, dt.month)].append((dt, val))

        imported_months_count = 0
        imported_days_count = 0

        for (yr, mo), entries in grouped.items():
            nb_jours_mois = calendar.monthrange(yr, mo)[1]
            start_date = datetime(yr, mo, 1)
            end_date = datetime(yr, mo, nb_jours_mois, 23, 59, 59)
            Consommation.query.filter(Consommation.compteur_id == meter_id, Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date).delete()

            if len(entries) == 1:
                vol_mois = entries[0][1]
                if vol_mois > 0:
                    df_mois = decouper_conso_mensuelle(vol_mois, yr, mo)
                    for _, row in df_mois.iterrows():
                        entry = Consommation(compteur_id=meter_id, volume=row['volume_journalier'], date_mesure=row['timestamp'])
                        db.session.add(entry)
                        imported_days_count += 1
                    imported_months_count += 1
            else:
                for dt, val in entries:
                    entry = Consommation(compteur_id=meter_id, volume=val, date_mesure=dt)
                    db.session.add(entry)
                    imported_days_count += 1
                imported_months_count += 1

        db.session.commit()
        return jsonify({
            "status": "success", 
            "message": f"Importation réussie : {imported_months_count} mois traités ({imported_days_count} jours enregistrés) pour {meter_id}."
        })

# 4. Suppression sélective de données
@app.route('/delete_data', methods=['POST'])
@login_required
@role_required('Admin')
def delete_data():
    try:
        annee = int(request.form.get('annee', 2026))
    except:
        annee = 2026
        
    type_suppr = request.form.get('type_suppr', 'year')
    meter_id = request.form.get('meter_id', 'REG-GOMA-001')
    
    if type_suppr == 'year':
        start_date = datetime(annee, 1, 1)
        end_date = datetime(annee, 12, 31, 23, 59, 59)
        Consommation.query.filter(Consommation.compteur_id == meter_id, Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date).delete()
        db.session.commit()
        return jsonify({"status": "success", "message": f"Données de l'année {annee} pour {meter_id} supprimées."})
        
    elif type_suppr == 'month':
        try:
            mois_cible = int(request.form.get('mois', 1))
        except:
            mois_cible = 1
        nb_jours_mois = calendar.monthrange(annee, mois_cible)[1]
        start_date = datetime(annee, mois_cible, 1)
        end_date = datetime(annee, mois_cible, nb_jours_mois, 23, 59, 59)
        Consommation.query.filter(Consommation.compteur_id == meter_id, Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date).delete()
        db.session.commit()
        return jsonify({"status": "success", "message": f"Données du mois {mois_cible}/{annee} pour {meter_id} supprimées."})
    return jsonify({"status": "error", "message": "Mauvais paramètres"})

# --- API STATE ENDPOINT ---
@app.route('/api/state')
def api_state():
    meter_id = request.args.get('meter_id', 'REG-GOMA-001')
    filter_month = request.args.get('filter')
    
    query = Consommation.query.filter_by(compteur_id=meter_id)
    
    if filter_month:
        try:
            annee, mois = map(int, filter_month.split('-'))
            start_date = datetime(annee, mois, 1)
            end_date = datetime(annee, mois, calendar.monthrange(annee, mois)[1], 23, 59, 59)
            query = query.filter(Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date)
        except Exception:
            pass
            
    logs = query.order_by(Consommation.date_mesure.desc()).limit(50).all()
    meter = Compteur.query.filter_by(id=meter_id).first()
    seuil = meter.seuil_actuel if meter else DEFAULT_SEUIL
    mode_ia = meter.mode_ia if meter else False
    
    return jsonify({
        "seuil_actuel": seuil,
        "instruction": "ON",
        "status": "active",
        "mode_ia": mode_ia,
        "logs": [{
            "timestamp": l.date_mesure.strftime('%d/%m à %H:%M:%S'),
            "volume": l.volume
        } for l in logs]
    })

# --- API REST MOBILE ANDROID (FLUTTER) ---

def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        token = None
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()

        if not token:
            return jsonify({"status": "error", "message": "Jeton d'authentification manquant."}), 401

        payload = verify_jwt_token(token)
        if not payload:
            return jsonify({"status": "error", "message": "Jeton JWT invalide ou expiré."}), 401

        user_sess = UserSession.query.filter_by(token=token).first()
        if not user_sess or user_sess.expires_at < datetime.now():
            return jsonify({"status": "error", "message": "Session expirée ou révoquée."}), 401

        request.user = user_sess.utilisateur
        return f(*args, **kwargs)
    return decorated

@app.route('/api/v1/auth/login', methods=['POST'])
def api_mobile_login():
    data = request.get_json(silent=True) or request.form
    meter_id = data.get('meter_id', '').strip()
    email = data.get('email', '').strip()
    password = data.get('password', '').strip()
    
    user = None
    meter = None
    
    if meter_id:
        meter = Compteur.query.get(meter_id)
        if meter:
            user = meter.utilisateur
    elif email:
        user = Utilisateur.query.filter_by(email=email).first()
        if user and user.compteurs:
            meter = user.compteurs[0]
            
    if user and check_password_hash(user.mot_de_passe, password):
        if not user.is_active:
            return jsonify({"status": "error", "message": "Votre compte est désactivé."}), 403
            
        # Génération d'un jeton JWT signé HS256
        token_str = generate_jwt_token(user, expires_days=30)
        expires_at = datetime.now() + timedelta(days=30)
        
        # Stocker en BD dans la table Session
        sess = UserSession(utilisateur_id=user.id, token=token_str, expires_at=expires_at)
        db.session.add(sess)
        db.session.commit()
        
        return jsonify({
            "status": "success",
            "token": token_str,
            "user": {
                "id": user.id,
                "nom": user.nom,
                "email": user.email,
                "role": user.role
            },
            "meter": {
                "id": meter.id if meter else None,
                "etat": meter.etat if meter else None,
                "seuil_actuel": meter.seuil_actuel if meter else None
            }
        })
        
    return jsonify({"status": "error", "message": "Identifiants ou ID Compteur incorrects."}), 401

@app.route('/api/v1/auth/logout', methods=['POST'])
@token_required
def api_mobile_logout():
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ")[1]
        UserSession.query.filter_by(token=token).delete()
        db.session.commit()
    return jsonify({"status": "success", "message": "Déconnexion réussie."})

@app.route('/api/v1/client/summary', methods=['GET'])
@token_required
def api_client_summary():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    
    if not meter:
        return jsonify({"status": "error", "message": "Aucun compteur associé à ce compte."}), 404
        
    latest_rec = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.desc()).first()
    last_conso = latest_rec.volume if latest_rec else 0.0
    last_sync = latest_rec.date_mesure.isoformat() if latest_rec else None
    
    # Statistiques globales
    total_conso = db.session.query(db.func.sum(Consommation.volume)).filter(Consommation.compteur_id == meter.id).scalar() or 0.0
    latest_pred = Prediction.query.filter(
        Prediction.compteur_id == meter.id,
        ~Prediction.modele.in_(HORIZON_MODELS),
    ).order_by(Prediction.date_prediction.desc()).first()
    
    return jsonify({
        "status": "success",
        "meter_id": meter.id,
        "etat": meter.etat,
        "instruction": meter.instruction,
        "mode_ia": meter.mode_ia,
        "seuil_actuel": meter.seuil_actuel,
        "last_conso": last_conso,
        "last_sync": last_sync,
        "total_conso": round(total_conso, 2),
        "latest_prediction": {
            "modele": latest_pred.modele,
            "resultat": latest_pred.resultat,
            "probabilite_pic": latest_pred.probabilite_pic,
            "confiance_modele": latest_pred.confiance_modele,
            "target_date": latest_pred.target_date.isoformat()
        } if latest_pred else None
    })

@app.route('/api/v1/client/history', methods=['GET'])
@token_required
def api_client_history():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    if not meter:
        return jsonify({"status": "error", "message": "Aucun compteur associé."}), 404
        
    limit_param = request.args.get('limit', type=int) or 100
    month_param = request.args.get('month') # 'YYYY-MM'
    
    query = Consommation.query.filter_by(compteur_id=meter.id)
    
    if month_param:
        try:
            annee, mois = map(int, month_param.split('-'))
            start_date = datetime(annee, mois, 1)
            nb_jours = calendar.monthrange(annee, mois)[1]
            end_date = datetime(annee, mois, nb_jours, 23, 59, 59)
            query = query.filter(Consommation.date_mesure >= start_date, Consommation.date_mesure <= end_date)
        except Exception:
            pass
            
    logs = query.order_by(Consommation.date_mesure.desc()).limit(limit_param).all()
    history = [
        {
            "id": l.id,
            "volume": l.volume,
            "date_mesure": l.date_mesure.isoformat()
        } for l in logs
    ]
    
    total_vol = sum(l.volume for l in logs)
    avg_vol = round(total_vol / len(logs), 2) if logs else 0.0
    max_vol = max((l.volume for l in logs), default=0.0)
    
    return jsonify({
        "status": "success",
        "meter_id": meter.id,
        "count": len(history),
        "total_volume": round(total_vol, 2),
        "average_volume": avg_vol,
        "max_volume": max_vol,
        "history": history
    })

@app.route('/api/v1/client/prediction', methods=['GET'])
@token_required
def api_client_prediction():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    if not meter:
        return jsonify({"status": "error", "message": "Aucun compteur associé."}), 404
        
    preds = Prediction.query.filter(
        Prediction.compteur_id == meter.id,
        ~Prediction.modele.in_(HORIZON_MODELS),
    ).order_by(Prediction.date_prediction.desc()).limit(30).all()
    pred_7j = Prediction.query.filter_by(compteur_id=meter.id, modele='RF_7J').order_by(Prediction.date_prediction.desc()).first()
    pred_30j = Prediction.query.filter_by(compteur_id=meter.id, modele='RF_30J').order_by(Prediction.date_prediction.desc()).first()
    pred_mois = Prediction.query.filter_by(compteur_id=meter.id, modele='RF_MOIS').order_by(Prediction.date_prediction.desc()).first()
    oos_skill = _OOS_SKILL_CACHE.get((meter.id, datetime.now().strftime('%Y-%m-%d')))
    latest_j1 = preds[0] if preds else None
    r2_app = latest_j1.confiance_modele if latest_j1 else 0.0
    proba_tendance = pred_7j.probabilite_pic if pred_7j else 0.0

    predictions = [
        {
            "id": p.id,
            "modele": p.modele,
            "resultat": p.resultat,
            "date_prediction": p.date_prediction.isoformat(),
            "target_date": p.target_date.isoformat(),
            "probabilite_pic": p.probabilite_pic,
            "confiance_modele": p.confiance_modele
        } for p in preds
    ]
    return jsonify({
        "status": "success",
        "meter_id": meter.id,
        "predictions": predictions,
        "pred_total_7j": pred_7j.resultat if pred_7j else None,
        "pred_total_30j": pred_30j.resultat if pred_30j else None,
        "pred_mois_suivant": pred_mois.resultat if pred_mois else None,
        "probabilite_pic_tendance": proba_tendance,
        "r2_apprentissage": r2_app,
        "competence_hors_echantillon": oos_skill
    })

@app.route('/api/v1/client/prediction/run', methods=['POST'])
@token_required
def api_client_prediction_run():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    if not meter:
        return jsonify({"status": "error", "message": "Aucun compteur associé."}), 404
        
    data = request.get_json(silent=True) or request.form
    model_type = data.get('model_type', 'RF') # 'RF', 'RL', 'RLog'
    
    historique = Consommation.query.filter_by(compteur_id=meter.id).order_by(Consommation.date_mesure.asc()).all()
    if not historique:
        return jsonify({"status": "error", "message": "Aucune donnée de consommation disponible pour exécuter l'IA."}), 400

    hist_list = [{'timestamp': c.date_mesure, 'volume_journalier': c.volume} for c in historique]
    hist_df = pd.DataFrame(hist_list)

    results, nom_modele, valeur_prediction, target_date = _run_meter_prediction(meter, hist_df, model_type=model_type)
    _create_peak_alert_if_needed(meter, results['probabilite_pic'], target_date)
    db.session.commit()
    
    return jsonify({
        "status": "success",
        "modele": nom_modele,
        "resultat": valeur_prediction,
        "probabilite_pic": results['probabilite_pic'],
        "probabilite_pic_tendance": results['probabilite_pic_tendance'],
        "confiance_modele": results['confiance_modele'],
        "r2_apprentissage": results['r2_apprentissage'],
        "competence_hors_echantillon": results['competence_hors_echantillon'],
        "pred_total_7j": results['pred_total_7j'],
        "pred_total_30j": results['pred_total_30j'],
        "pred_mois_suivant": results['pred_mois_suivant'],
        "target_date": target_date.isoformat()
    })

@app.route('/api/v1/client/profile', methods=['GET'])
@token_required
def api_client_profile():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    return jsonify({
        "status": "success",
        "user": {
            "id": user.id,
            "nom": user.nom,
            "email": user.email,
            "role": user.role,
            "is_active": user.is_active,
            "date_creation": user.date_creation.isoformat()
        },
        "meter": {
            "id": meter.id,
            "etat": meter.etat,
            "seuil_actuel": meter.seuil_actuel,
            "instruction": meter.instruction,
            "mode_ia": meter.mode_ia
        } if meter else None
    })

@app.route('/api/v1/client/profile/update', methods=['POST', 'PUT'])
@token_required
def api_client_profile_update():
    user = request.user
    data = request.get_json(silent=True) or request.form
    
    nom = data.get('nom', '').strip()
    email = data.get('email', '').strip()
    old_password = data.get('old_password', '').strip()
    new_password = data.get('new_password', '').strip()
    
    if nom:
        user.nom = nom
        
    if email and email != user.email:
        existing = Utilisateur.query.filter_by(email=email).first()
        if existing and existing.id != user.id:
            return jsonify({"status": "error", "message": "Cet e-mail est déjà utilisé."}), 400
        user.email = email
        
    if new_password:
        if not old_password or not check_password_hash(user.mot_de_passe, old_password):
            return jsonify({"status": "error", "message": "L'ancien mot de passe est incorrect."}), 400
        user.mot_de_passe = generate_password_hash(new_password)
        
    db.session.commit()
    
    return jsonify({
        "status": "success",
        "message": "Profil mis à jour avec succès.",
        "user": {
            "id": user.id,
            "nom": user.nom,
            "email": user.email
        }
    })

@app.route('/api/v1/client/meter/update', methods=['POST'])
@token_required
def api_client_meter_update():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    if not meter:
        return jsonify({"status": "error", "message": "Aucun compteur associé."}), 404
        
    data = request.get_json(silent=True) or request.form
    
    if 'seuil_actuel' in data:
        try:
            meter.seuil_actuel = float(data['seuil_actuel'])
        except (ValueError, TypeError):
            pass
            
    if 'mode_ia' in data:
        meter.mode_ia = bool(data['mode_ia'])
        
    if 'instruction' in data and data['instruction'] in ['ON', 'OFF', 'RESET_CONSO']:
        meter.instruction = data['instruction']
        
    db.session.commit()
    
    return jsonify({
        "status": "success",
        "message": "Paramètres du compteur mis à jour.",
        "meter": {
            "id": meter.id,
            "seuil_actuel": meter.seuil_actuel,
            "mode_ia": meter.mode_ia,
            "instruction": meter.instruction
        }
    })

@app.route('/api/v1/client/notifications', methods=['GET'])
@token_required
def api_client_notifications():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    
    notifs = Notification.query.filter_by(utilisateur_id=user.id).order_by(Notification.date_envoi.desc()).all()
    alerts = Alerte.query.filter_by(compteur_id=meter.id).order_by(Alerte.date_alerte.desc()).all() if meter else []
    
    return jsonify({
        "status": "success",
        "notifications": [
            {
                "id": n.id,
                "titre": n.titre,
                "message": n.message,
                "date_envoi": n.date_envoi.isoformat(),
                "est_lue": n.est_lue
            } for n in notifs
        ],
        "alerts": [
            {
                "id": a.id,
                "message": a.message,
                "type_alerte": a.type_alerte,
                "date_alerte": a.date_alerte.isoformat(),
                "est_lue": a.est_lue
            } for a in alerts
        ]
    })

@app.route('/api/v1/client/notifications/read', methods=['POST'])
@token_required
def api_client_notifications_read():
    user = request.user
    meter = user.compteurs[0] if user.compteurs else None
    data = request.get_json(silent=True) or request.form
    
    notif_id = data.get('notification_id')
    alert_id = data.get('alert_id')
    read_all = data.get('all', False)
    
    if read_all:
        Notification.query.filter_by(utilisateur_id=user.id).update({Notification.est_lue: True})
        if meter:
            Alerte.query.filter_by(compteur_id=meter.id).update({Alerte.est_lue: True})
    else:
        if notif_id:
            n = Notification.query.filter_by(id=notif_id, utilisateur_id=user.id).first()
            if n: n.est_lue = True
        if alert_id and meter:
            a = Alerte.query.filter_by(id=alert_id, compteur_id=meter.id).first()
            if a: a.est_lue = True
            
    db.session.commit()
    return jsonify({"status": "success", "message": "Statut de lecture mis à jour."})

if __name__ == '__main__':
    app.run(debug=True)