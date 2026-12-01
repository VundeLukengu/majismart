import os
import random
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash
from models import db, Utilisateur, Compteur, Consommation, Prediction, Alerte, Notification
from data_processor import decouper_conso_mensuelle

def parse_and_seed_data_txt(meter_id):
    txt_path = os.path.join(os.path.dirname(__file__), 'Data.txt')
    if not os.path.exists(txt_path):
        print(f"Fichier Data.txt non trouvé à {txt_path}")
        return 0
        
    print(f"Chargement des données réelles depuis {txt_path}...")
    records_count = 0
    
    with open(txt_path, 'r', encoding='utf-8') as f:
        lines = f.readlines()
        
    for line in lines:
        line = line.strip()
        if not line or '|' not in line or 'Date' in line or '---' in line:
            continue
        parts = [p.strip() for p in line.split('|') if p.strip()]
        if len(parts) >= 2:
            date_str = parts[0]   # '15/06/2024'
            conso_str = parts[1]  # '10870'
            try:
                dt = datetime.strptime(date_str, '%d/%m/%Y')
                vol_mois = float(conso_str)
                df_daily = decouper_conso_mensuelle(vol_mois, dt.year, dt.month)
                
                for _, row in df_daily.iterrows():
                    date_mes = row['timestamp'].to_pydatetime()
                    vol_jour = round(float(row['volume_journalier']), 2)
                    
                    conso = Consommation(
                        compteur_id=meter_id,
                        volume=vol_jour,
                        date_mesure=date_mes
                    )
                    db.session.add(conso)
                    records_count += 1
            except Exception as e:
                print(f"Erreur parsing ligne '{line}': {e}")
                
    db.session.commit()
    print(f"  > {records_count} jours de consommations historiques insérés depuis Data.txt !")
    return records_count

def seed_database():
    print("Initialisation de la base de données MajiSmart...")
    
    # S'assurer que le dossier instance existe avec un chemin absolu
    basedir = os.path.abspath(os.path.dirname(__file__))
    instance_dir = os.path.join(basedir, 'instance')
    if not os.path.exists(instance_dir):
        os.makedirs(instance_dir, exist_ok=True)
        
    db.create_all()
    
    # Vérifier si les comptes existent déjà
    if Utilisateur.query.count() == 0:
        print("1. Création du compte Admin (Supervision REGIDESO)...")
        admin_user = Utilisateur(
            nom="REGIDESO Goma",
            email="admin@regideso.cd",
            mot_de_passe=generate_password_hash("password"),
            role="Admin",
            is_active=True
        )
        db.session.add(admin_user)
        db.session.commit()
        
        print("2. Création de l'abonné unique de démonstration (Audit User Goma)...")
        user = Utilisateur(
            nom="Audit User Goma",
            email="audit_client@gmail.com",
            mot_de_passe=generate_password_hash("passwordclient1"),
            role="client",
            is_active=True
        )
        db.session.add(user)
        db.session.commit()
        
        meter_id = "REG-GOMA-AUDIT"
        meter = Compteur(
            id=meter_id,
            utilisateur_id=user.id,
            etat="active",
            seuil_actuel=400.0,
            instruction="ON",
            mode_ia=True
        )
        db.session.add(meter)
        db.session.commit()
        
        print(f"  > Abonné créé : {user.nom} ({user.email}) | Compteur : {meter_id}")
    else:
        user = Utilisateur.query.filter_by(role="client").first()
        meter = user.compteurs[0] if user and user.compteurs else None
        meter_id = meter.id if meter else "REG-GOMA-AUDIT"

    # Si aucune consommation n'existe encore
    if Consommation.query.filter_by(compteur_id=meter_id).count() == 0:
        print("3. Importation des consommations réelles depuis Data.txt...")
        count = parse_and_seed_data_txt(meter_id)
        
        if count == 0:
            start_date = datetime.now() - timedelta(days=45)
            for day in range(45):
                current_date = start_date + timedelta(days=day)
                volume = round(random.uniform(350.0, 420.0), 2)
                record = Consommation(
                    compteur_id=meter_id,
                    volume=volume,
                    date_mesure=current_date
                )
                db.session.add(record)
            db.session.commit()
            
        latest_conso = Consommation.query.filter_by(compteur_id=meter_id).order_by(Consommation.date_mesure.desc()).first()
        last_val = latest_conso.volume if latest_conso else 390.0
        
        pred_rf = Prediction(
            compteur_id=meter_id,
            modele="Random Forest",
            resultat=round(last_val * 1.02, 2),
            date_prediction=datetime.now() - timedelta(hours=2),
            target_date=datetime.now() + timedelta(days=1),
            probabilite_pic=15.0,
            confiance_modele=96.8
        )
        pred_rl = Prediction(
            compteur_id=meter_id,
            modele="Régression linéaire",
            resultat=round(last_val * 0.98, 2),
            date_prediction=datetime.now() - timedelta(hours=2),
            target_date=datetime.now() + timedelta(days=1),
            probabilite_pic=5.0,
            confiance_modele=94.2
        )
        db.session.add_all([pred_rf, pred_rl])
        
        alert = Alerte(
            compteur_id=meter_id,
            message="Pic de consommation journalier détecté (Volume supérieur au seuil recommandé de 400.0 L).",
            type_alerte="overconsumption",
            date_alerte=datetime.now() - timedelta(days=2),
            est_lue=False
        )
        notif = Notification(
            utilisateur_id=user.id,
            titre="Recommandation d'économie d'eau",
            message="Votre consommation globale suit la courbe prédictive. Continuez vos efforts d'optimisation.",
            date_envoi=datetime.now() - timedelta(days=1),
            est_lue=False
        )
        db.session.add_all([alert, notif])
        db.session.commit()
        
    print("Base de données réinitialisée et alimentée avec succès depuis Data.txt !")

if __name__ == "__main__":
    from app import app
    with app.app_context():
        db.drop_all()
        seed_database()
