from flask_sqlalchemy import SQLAlchemy
from datetime import datetime

db = SQLAlchemy()

class Utilisateur(db.Model):
    __tablename__ = 'utilisateurs'
    id = db.Column(db.Integer, primary_key=True)
    nom = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    mot_de_passe = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), nullable=False)  # 'client' or 'Admin'
    is_active = db.Column(db.Boolean, default=True)
    date_creation = db.Column(db.DateTime, default=datetime.utcnow)

    # Relationships
    compteurs = db.relationship('Compteur', backref='utilisateur', lazy=True)
    notifications = db.relationship('Notification', backref='utilisateur', cascade="all, delete-orphan")
    sessions = db.relationship('Session', backref='utilisateur', cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Utilisateur {self.email} ({self.role})>"

class Compteur(db.Model):
    __tablename__ = 'compteurs'
    id = db.Column(db.String(50), primary_key=True)  # meter_id (e.g., 'REG-GOMA-001')
    utilisateur_id = db.Column(db.Integer, db.ForeignKey('utilisateurs.id'), nullable=True)
    etat = db.Column(db.String(20), default="active")  # 'active', 'suspended'
    date_installation = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Meter parameters
    seuil_actuel = db.Column(db.Float, default=10.0)
    instruction = db.Column(db.String(20), default="ON")  # 'ON', 'OFF', 'RESET_CONSO'
    mode_ia = db.Column(db.Boolean, default=True)

    # Relationships
    consommations = db.relationship('Consommation', backref='compteur', cascade="all, delete-orphan", lazy=True)
    predictions = db.relationship('Prediction', backref='compteur', cascade="all, delete-orphan", lazy=True)
    alertes = db.relationship('Alerte', backref='compteur', cascade="all, delete-orphan", lazy=True)

    def __repr__(self):
        return f"<Compteur {self.id} ({self.etat})>"

class Consommation(db.Model):
    __tablename__ = 'consommations'
    id = db.Column(db.Integer, primary_key=True)
    compteur_id = db.Column(db.String(50), db.ForeignKey('compteurs.id'), nullable=False)
    volume = db.Column(db.Float, nullable=False)
    date_mesure = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<Consommation {self.compteur_id}: {self.volume}L @ {self.date_mesure}>"

class Prediction(db.Model):
    __tablename__ = 'predictions'
    id = db.Column(db.Integer, primary_key=True)
    compteur_id = db.Column(db.String(50), db.ForeignKey('compteurs.id'), nullable=False)
    modele = db.Column(db.String(50), nullable=False)  # 'Linear Regression', 'Logistic Regression', 'Random Forest'
    resultat = db.Column(db.Float, nullable=False)
    date_prediction = db.Column(db.DateTime, default=datetime.utcnow)
    target_date = db.Column(db.DateTime, nullable=False)
    probabilite_pic = db.Column(db.Float, default=0.0)
    confiance_modele = db.Column(db.Float, default=0.0)

    def __repr__(self):
        return f"<Prediction for Compteur {self.compteur_id} via {self.modele}: {self.resultat}L>"

# --- EXTENSIONS NON ESSENTIELLES ---
class Alerte(db.Model):
    __tablename__ = 'alertes'
    id = db.Column(db.Integer, primary_key=True)
    compteur_id = db.Column(db.String(50), db.ForeignKey('compteurs.id'), nullable=False)
    message = db.Column(db.String(250), nullable=False)
    type_alerte = db.Column(db.String(50), default="leak")  # 'leak', 'overconsumption', 'anomaly'
    date_alerte = db.Column(db.DateTime, default=datetime.utcnow)
    est_lue = db.Column(db.Boolean, default=False)

    def __repr__(self):
        return f"<Alerte {self.type_alerte} for Compteur {self.compteur_id}>"

# --- EXTENSIONS NON ESSENTIELLES ---
class Notification(db.Model):
    __tablename__ = 'notifications'
    id = db.Column(db.Integer, primary_key=True)
    utilisateur_id = db.Column(db.Integer, db.ForeignKey('utilisateurs.id'), nullable=False)
    titre = db.Column(db.String(100), nullable=False)
    message = db.Column(db.Text, nullable=False)
    date_envoi = db.Column(db.DateTime, default=datetime.utcnow)
    est_lue = db.Column(db.Boolean, default=False)

    def __repr__(self):
        return f"<Notification '{self.titre}' to User {self.utilisateur_id}>"

# --- EXTENSIONS NON ESSENTIELLES ---
class Session(db.Model):
    __tablename__ = 'sessions'
    id = db.Column(db.Integer, primary_key=True)
    utilisateur_id = db.Column(db.Integer, db.ForeignKey('utilisateurs.id'), nullable=False)
    token = db.Column(db.String(250), unique=True, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

# --- SÉCURITÉ M2M : NONCES REÇUS DE LA PASSERELLE ---
class GatewayNonce(db.Model):
    __tablename__ = 'gateway_nonces'
    id = db.Column(db.Integer, primary_key=True)
    nonce = db.Column(db.String(64), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    def __repr__(self):
        return f"<GatewayNonce {self.nonce} @ {self.created_at}>"
