import unittest
import json
import os
import time
import uuid
import hmac
import hashlib
from app import app, db, verify_jwt_token, run_daily_predictions
from models import Utilisateur, Compteur, Consommation, Prediction, Alerte, Notification, GatewayNonce
from werkzeug.security import generate_password_hash
from datetime import datetime, timedelta

TEST_GATEWAY_SECRET = "test_super_secret_key_majismart_m2m_2026_abcdef0123456789"

def generate_signed_headers(method, path, body, secret=TEST_GATEWAY_SECRET, timestamp=None, nonce=None):
    if timestamp is None:
        timestamp = str(time.time())
    if nonce is None:
        nonce = uuid.uuid4().hex
    if isinstance(body, str):
        body_bytes = body.encode('utf-8')
    else:
        body_bytes = body

    canonical = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n".encode('utf-8') + body_bytes
    signature = hmac.new(secret.encode('utf-8'), canonical, hashlib.sha256).hexdigest()
    return {
        'X-MajiSmart-Timestamp': timestamp,
        'X-MajiSmart-Nonce': nonce,
        'X-MajiSmart-Signature': signature
    }

class MajiSmartTests(unittest.TestCase):
    def setUp(self):
        app.config['TESTING'] = True
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        os.environ['MAJISMART_GATEWAY_SECRET'] = TEST_GATEWAY_SECRET
        self.app = app.test_client()
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.seed_test_data()

    def tearDown(self):
        with app.app_context():
            db.session.remove()
            db.drop_all()

    def seed_test_data(self):
        # 1. Admin REGIDESO
        admin = Utilisateur(
            nom="REGIDESO Goma",
            email="admin@regideso.cd",
            mot_de_passe=generate_password_hash("password"),
            role="Admin",
            is_active=True
        )
        db.session.add(admin)

        # 2. Client de test
        client = Utilisateur(
            nom="Jean-Pierre Kabangu",
            email="client1@gmail.com",
            mot_de_passe=generate_password_hash("passwordclient1"),
            role="client",
            is_active=True
        )
        db.session.add(client)
        db.session.commit()

        # 3. Compteur
        compteur = Compteur(
            id="REG-GOMA-001",
            utilisateur_id=client.id,
            etat="active",
            seuil_actuel=10.0,
            instruction="ON",
            mode_ia=True
        )
        db.session.add(compteur)
        
        # 4. Consommations (7 jours d'historique minimum pour faire tourner l'IA)
        start_date = datetime.now() - timedelta(days=10)
        for i in range(10):
            conso = Consommation(
                compteur_id="REG-GOMA-001",
                volume=12.0 + (i * 0.5),
                date_mesure=start_date + timedelta(days=i)
            )
            db.session.add(conso)
        
        db.session.commit()

    # --- TESTS GENERAL / LOGIN ---
    
    def test_login_client_success(self):
        response = self.app.post('/login', data=dict(
            login_input="client1@gmail.com",
            password="passwordclient1"
        ), follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Espace Abonn", response.data)

    def test_login_admin_success(self):
        response = self.app.post('/login', data=dict(
            login_input="admin@regideso.cd",
            password="password"
        ), follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Supervision", response.data)

    def test_login_failure(self):
        response = self.app.post('/login', data=dict(
            login_input="admin@regideso.cd",
            password="wrongpassword"
        ), follow_redirects=True)
        self.assertIn(b"Identifiants incorrects.", response.data)

    # --- TESTS RBAC / DROITS D'ACCÈS ---
    
    def test_client_cannot_access_admin_pages(self):
        with self.app.session_transaction() as sess:
            sess['user_id'] = 2
            sess['username'] = "Jean-Pierre Kabangu"
            sess['user_role'] = "client"

        response = self.app.get('/clients')
        self.assertEqual(response.status_code, 403)

    def test_admin_cannot_access_client_pages(self):
        with self.app.session_transaction() as sess:
            sess['user_id'] = 1
            sess['username'] = "REGIDESO Goma"
            sess['user_role'] = "Admin"

        response = self.app.get('/home')
        self.assertEqual(response.status_code, 403)

    # --- GESTION ADMINISTRATIVE (REGIDESO) ---
    
    def test_admin_create_client(self):
        with self.app.session_transaction() as sess:
            sess['user_id'] = 1
            sess['user_role'] = "Admin"

        response = self.app.post('/clients/create', data=dict(
            nom="Marie-Thérèse Mwamba",
            email="client2@gmail.com",
            password="passwordclient2",
            meter_id="REG-GOMA-002"
        ), follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Compte client de Marie-Th\xc3\xa9r\xc3\xa8se Mwamba cr\xc3\xa9\xc3\xa9", response.data)

        with app.app_context():
            user = Utilisateur.query.filter_by(email="client2@gmail.com").first()
            self.assertIsNotNone(user)
            self.assertEqual(user.nom, "Marie-Thérèse Mwamba")
            meter = Compteur.query.filter_by(id="REG-GOMA-002").first()
            self.assertIsNotNone(meter)
            self.assertEqual(meter.utilisateur_id, user.id)

    def test_admin_toggle_client_status(self):
        with self.app.session_transaction() as sess:
            sess['user_id'] = 1
            sess['user_role'] = "Admin"

        response = self.app.post('/client/2/toggle', follow_redirects=True)
        self.assertIn(b"d\xc3\xa9sactiv\xc3\xa9 avec succ\xc3\xa8s", response.data)
        
        with app.app_context():
            user = Utilisateur.query.get(2)
            self.assertFalse(user.is_active)

        response = self.app.post('/client/2/toggle', follow_redirects=True)
        self.assertIn(b"activ\xc3\xa9 avec succ\xc3\xa8s", response.data)
        
        with app.app_context():
            user = Utilisateur.query.get(2)
            self.assertTrue(user.is_active)

    # --- SÉCURITÉ M2M & SIGNATURE HMAC-SHA256 (10 TESTS OBLIGATOIRES) ---

    def test_1_valid_signed_request_accepted(self):
        """1. Une requête correctement signée est acceptée."""
        body = "REG-GOMA-001;15.250"
        headers = generate_signed_headers("POST", "/api/sync", body)
        headers['Content-Type'] = 'text/plain'
        response = self.app.post('/api/sync', data=body, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.decode('utf-8'), "ON;10.0")

    def test_2_request_without_signature_rejected(self):
        """2. Une requête sans signature est rejetée."""
        body = "REG-GOMA-001;15.250"
        response = self.app.post('/api/sync', data=body, content_type='text/plain')
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"ERROR", response.data)

    def test_3_incorrect_signature_rejected(self):
        """3. Une signature incorrecte est rejetée."""
        body = "REG-GOMA-001;15.250"
        headers = generate_signed_headers("POST", "/api/sync", body, secret="wrong_secret_key_12345")
        headers['Content-Type'] = 'text/plain'
        response = self.app.post('/api/sync', data=body, headers=headers)
        self.assertEqual(response.status_code, 403)
        self.assertIn(b"Signature HMAC-SHA256 invalide", response.data)

    def test_4_tampered_body_rejected(self):
        """4. Une requête dont le corps a été modifié après signature est rejetée."""
        original_body = "REG-GOMA-001;15.250"
        headers = generate_signed_headers("POST", "/api/sync", original_body)
        headers['Content-Type'] = 'text/plain'
        tampered_body = "REG-GOMA-001;9999.0"  # Corps modifié en transit
        response = self.app.post('/api/sync', data=tampered_body, headers=headers)
        self.assertEqual(response.status_code, 403)
        self.assertIn(b"Signature HMAC-SHA256 invalide ou corps", response.data)

    def test_5_expired_timestamp_rejected(self):
        """5. Une requête dont l'horodatage est trop ancien est rejetée."""
        body = "REG-GOMA-001;15.250"
        old_time = str(time.time() - 400)  # 400 secondes (> 300s / 5min)
        headers = generate_signed_headers("POST", "/api/sync", body, timestamp=old_time)
        headers['Content-Type'] = 'text/plain'
        response = self.app.post('/api/sync', data=body, headers=headers)
        self.assertEqual(response.status_code, 401)
        self.assertIn("horodatage hors de la", response.data.decode('utf-8'))

    def test_6_nonce_reuse_rejected(self):
        """6. La réutilisation d'un nonce est rejetée (anti-rejeu)."""
        body = "REG-GOMA-001;15.250"
        fixed_nonce = "fixed_replay_test_nonce_12345678"
        headers1 = generate_signed_headers("POST", "/api/sync", body, nonce=fixed_nonce)
        headers1['Content-Type'] = 'text/plain'
        
        # Première requête : acceptée
        res1 = self.app.post('/api/sync', data=body, headers=headers1)
        self.assertEqual(res1.status_code, 200)

        # Deuxième requête avec exactement le même nonce : rejetée
        headers2 = generate_signed_headers("POST", "/api/sync", body, nonce=fixed_nonce)
        headers2['Content-Type'] = 'text/plain'
        res2 = self.app.post('/api/sync', data=body, headers=headers2)
        self.assertEqual(res2.status_code, 403)
        self.assertIn(b"Nonce", res2.data)

    def test_7_negative_or_non_numeric_volume_rejected(self):
        """7. Un volume négatif ou non numérique est rejeté."""
        # Volume négatif
        body_neg = "REG-GOMA-001;-5.0"
        headers_neg = generate_signed_headers("POST", "/api/sync", body_neg)
        headers_neg['Content-Type'] = 'text/plain'
        res_neg = self.app.post('/api/sync', data=body_neg, headers=headers_neg)
        self.assertEqual(res_neg.status_code, 400)
        self.assertIn(b"Volume", res_neg.data)

        # Volume non numérique
        body_alpha = "REG-GOMA-001;abc_invalid"
        headers_alpha = generate_signed_headers("POST", "/api/sync", body_alpha)
        headers_alpha['Content-Type'] = 'text/plain'
        res_alpha = self.app.post('/api/sync', data=body_alpha, headers=headers_alpha)
        self.assertEqual(res_alpha.status_code, 400)
        self.assertIn(b"Volume", res_alpha.data)

    def test_8_valid_request_updates_daily_cumulative_consumption(self):
        """8. Une requête valide continue de mettre à jour correctement la consommation journalière."""
        # 1er relevé du jour : 20.0 L
        body1 = "REG-GOMA-001;20.0"
        headers1 = generate_signed_headers("POST", "/api/sync", body1)
        headers1['Content-Type'] = 'text/plain'
        res1 = self.app.post('/api/sync', data=body1, headers=headers1)
        self.assertEqual(res1.status_code, 200)

        # 2e relevé du jour cumulatif qui monte : 55.0 L
        body2 = "REG-GOMA-001;55.0"
        headers2 = generate_signed_headers("POST", "/api/sync", body2)
        headers2['Content-Type'] = 'text/plain'
        res2 = self.app.post('/api/sync', data=body2, headers=headers2)
        self.assertEqual(res2.status_code, 200)

        # Vérifier en base : 1 seule entrée pour aujourd'hui avec volume consolidé à 55.0 L
        with app.app_context():
            now = datetime.now()
            start_day = datetime(now.year, now.month, now.day, 0, 0, 0)
            end_day = datetime(now.year, now.month, now.day, 23, 59, 59)
            conso_today = Consommation.query.filter(
                Consommation.compteur_id == "REG-GOMA-001",
                Consommation.date_mesure >= start_day,
                Consommation.date_mesure <= end_day
            ).all()
            self.assertEqual(len(conso_today), 1)
            self.assertEqual(conso_today[0].volume, 55.0)

    def test_9_valve_and_threshold_response_compatible_with_gateway(self):
        """9. La réponse existante relative à l'électrovanne et au seuil reste compatible avec le script relais."""
        with app.app_context():
            m = Compteur.query.get("REG-GOMA-001")
            m.instruction = "OFF"
            m.seuil_actuel = 450.5
            db.session.commit()

        # Envoi d'une trame JSON simulant Sender_.py
        json_payload = json.dumps({"meter_id": "REG-GOMA-001", "volume": 12.5})
        headers = generate_signed_headers("POST", "/api/sync", json_payload)
        headers['Content-Type'] = 'application/json'

        res = self.app.post('/api/sync', data=json_payload, headers=headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data.decode('utf-8'), "OFF;450.5")
        parts = res.data.decode('utf-8').split(";")
        self.assertEqual(parts[0], "OFF")
        self.assertEqual(float(parts[1]), 450.5)

    def test_10_client_and_admin_auth_remain_operational(self):
        """10. Les fonctionnalités d'authentification des clients et du distributeur restent opérationnelles."""
        # 1. Login Mobile API
        login_res = self.app.post('/api/v1/auth/login', json=dict(
            meter_id="REG-GOMA-001",
            password="passwordclient1"
        ))
        self.assertEqual(login_res.status_code, 200)
        data = json.loads(login_res.data)
        token = data['token']

        # 2. Consultation autorisée via Bearer
        auth_headers = {'Authorization': f'Bearer {token}'}
        sum_res = self.app.get('/api/v1/client/summary', headers=auth_headers)
        self.assertEqual(sum_res.status_code, 200)
        self.assertEqual(json.loads(sum_res.data)['meter_id'], "REG-GOMA-001")

        # 3. Consultation refusée sans token
        unauth_res = self.app.get('/api/v1/client/summary')
        self.assertEqual(unauth_res.status_code, 401)

    # --- MOTEUR PREDICTIF IA (PAR MODELE) ---
    
    def test_run_ai_models(self):
        # Accès refusé si non authentifié (redirection vers login)
        unauth_res = self.app.post('/run_ai', data=dict(meter_id="REG-GOMA-001", model_type="RF"))
        self.assertEqual(unauth_res.status_code, 302)

        # Accès refusé pour un client (403)
        with self.app.session_transaction() as sess:
            sess['user_id'] = 2
            sess['user_role'] = "client"
        forbidden_res = self.app.post('/run_ai', data=dict(meter_id="REG-GOMA-001", model_type="RF"))
        self.assertEqual(forbidden_res.status_code, 403)

        # Accès autorisé pour le rôle Admin
        with self.app.session_transaction() as sess:
            sess['user_id'] = 1
            sess['user_role'] = "Admin"

        # 1. Régression Linéaire
        response = self.app.post('/run_ai', data=dict(
            meter_id="REG-GOMA-001",
            model_type="RL"
        ))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['modele'], 'Régression linéaire')
        self.assertTrue(data['resultat'] > 0)

        # 2. Random Forest
        response = self.app.post('/run_ai', data=dict(
            meter_id="REG-GOMA-001",
            model_type="RF"
        ))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['modele'], 'Random Forest')
        self.assertTrue(data['resultat'] > 0)

        # 3. Régression Logistique
        response = self.app.post('/run_ai', data=dict(
            meter_id="REG-GOMA-001",
            model_type="RLog"
        ))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['modele'], 'Régression logistique')

    def test_11_jwt_token_structure_and_tamper_rejected(self):
        """11. L'API mobile émet un vrai JWT HS256 et rejette tout jeton altéré."""
        login_res = self.app.post('/api/v1/auth/login', json=dict(
            meter_id="REG-GOMA-001",
            password="passwordclient1"
        ))
        self.assertEqual(login_res.status_code, 200)
        token = json.loads(login_res.data)['token']
        self.assertEqual(len(token.split('.')), 3)

        payload = verify_jwt_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload['role'], 'client')

        # Altération de la signature JWT
        tampered_token = token[:-4] + "abcd"
        res_tampered = self.app.get('/api/v1/client/summary', headers={'Authorization': f'Bearer {tampered_token}'})
        self.assertEqual(res_tampered.status_code, 401)

    def test_12_municipal_aggregation_and_reports_export(self):
        """12. L'Admin peut consulter l'agrégation municipale et exporter les rapports CSV et PDF."""
        with self.app.session_transaction() as sess:
            sess['user_id'] = 1
            sess['user_role'] = "Admin"

        page_res = self.app.get('/clients')
        self.assertEqual(page_res.status_code, 200)
        self.assertIn(b"Pr\xc3\xa9vision Municipale (J+1)", page_res.data)

        csv_res = self.app.get('/reports/export?format=csv')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('text/csv', csv_res.content_type)
        self.assertIn("RAPPORT NORMALISE MAJISMART", csv_res.data.decode('utf-8-sig'))

        pdf_res = self.app.get('/reports/export?format=pdf')
        self.assertEqual(pdf_res.status_code, 200)
        self.assertIn('application/pdf', pdf_res.content_type)
        self.assertTrue(pdf_res.data.startswith(b'%PDF-'))

    def test_13_daily_predictions_task(self):
        """13. La fonction autonome run_daily_predictions génère les prévisions quotidiennes."""
        processed, alerts = run_daily_predictions()
        self.assertGreaterEqual(processed, 1)

    def test_14_sync_delta_mode_and_threshold_alert(self):
        """14. Le mode delta additionne proprement les relevés et déclenche l'alerte sur le cumul du jour."""
        payload1 = json.dumps({"meter_id": "REG-GOMA-001", "delta": 6.0})
        res1 = self.app.post('/api/sync', data=payload1, headers={
            **generate_signed_headers("POST", "/api/sync", payload1),
            'Content-Type': 'application/json'
        })
        self.assertEqual(res1.status_code, 200)

        payload2 = json.dumps({"meter_id": "REG-GOMA-001", "delta": 6.0})
        res2 = self.app.post('/api/sync', data=payload2, headers={
            **generate_signed_headers("POST", "/api/sync", payload2),
            'Content-Type': 'application/json'
        })
        self.assertEqual(res2.status_code, 200)

        with app.app_context():
            now = datetime.now()
            start_day = datetime(now.year, now.month, now.day, 0, 0, 0)
            conso = Consommation.query.filter(
                Consommation.compteur_id == "REG-GOMA-001",
                Consommation.date_mesure >= start_day
            ).first()
            self.assertIsNotNone(conso)
            self.assertAlmostEqual(conso.volume, 12.0, places=3)
            alerte = Alerte.query.filter_by(compteur_id="REG-GOMA-001", type_alerte="overconsumption").first()
            self.assertIsNotNone(alerte)

    def test_15_sync_reset_conso_clears_after_delivery(self):
        """15. L'instruction RESET_CONSO est envoyée une seule fois puis réinitialisée à ON."""
        with app.app_context():
            m = Compteur.query.get("REG-GOMA-001")
            m.instruction = "RESET_CONSO"
            db.session.commit()

        payload1 = json.dumps({"meter_id": "REG-GOMA-001", "volume": 15.0})
        res1 = self.app.post('/api/sync', data=payload1, headers={
            **generate_signed_headers("POST", "/api/sync", payload1),
            'Content-Type': 'application/json'
        })
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.data.decode('utf-8'), "RESET_CONSO;10.0")

        payload2 = json.dumps({"meter_id": "REG-GOMA-001", "volume": 0.0})
        res2 = self.app.post('/api/sync', data=payload2, headers={
            **generate_signed_headers("POST", "/api/sync", payload2),
            'Content-Type': 'application/json'
        })
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.data.decode('utf-8'), "ON;10.0")

if __name__ == '__main__':
    unittest.main()
