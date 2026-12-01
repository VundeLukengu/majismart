import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import r2_score
from datetime import timedelta

class AIPredictor:
    def __init__(self, peak_multiplier=1.2):
        self.peak_multiplier = peak_multiplier
        # 1. Modèle Quantitatif (Valeur exacte attendue)
        # La régression linéaire capte la tendance macroscopique (hausse/baisse sur le long terme).
        # Poids (theta) ajustés pour minimiser l'erreur quadratique moyenne (MSE).
        self.lin_reg = LinearRegression()
        
        # 2. Modèle Qualitatif (Risque de pic proportionnel)
        # La régression logistique classifie 0 ou 1, mais nous intéresse pour sa probabilité estimée via fonction sigmoïde.
        # Minimisation de la Log-Loss.
        self.log_reg = LogisticRegression(class_weight='balanced', max_iter=1000)
        
        # 3. Modèle Non-Linéaire (Saisonnalité & Chocs)
        # Le Random Forest capte les variations mensuelles/hebdomadaires et interactions asymétriques.
        self.rf_reg = RandomForestRegressor(n_estimators=100, random_state=42)
        
    def extract_features(self, df):
        """Intégration d'ingénierie des caractéristiques temporelles (Feature Engineering)"""
        df_feats = df.copy()
        df_feats['timestamp'] = pd.to_datetime(df_feats['timestamp'])
        df_feats['jour_index'] = np.arange(len(df_feats))
        df_feats['day_of_week'] = df_feats['timestamp'].dt.dayofweek
        df_feats['day_of_month'] = df_feats['timestamp'].dt.day
        
        # Smoothing trend (moyenne mobile 7 jours)
        if len(df_feats) >= 7:
            df_feats['rolling_mean'] = df_feats['volume_journalier'].rolling(window=7, min_periods=1).mean()
        else:
            df_feats['rolling_mean'] = df_feats['volume_journalier'].mean()
            
        features = ['jour_index', 'day_of_week', 'day_of_month']
        if len(df_feats) >= 7:
            features.append('rolling_mean')
            
        return df_feats[features].values, df_feats['rolling_mean'].iloc[-1]
        
    def predict(self, history_df):
        """
        Exécute la prédiction conjointe des 3 modèles selon la méthodologie exigée.
        Entrée: DataFrame brut [timestamp, volume_journalier]
        Sortie: dict(volume_predit, probabilite_pic, confiance_modele)
        """
        # Sécurité: Modèle robuste en gérant le manque d'historique (fallback)
        if history_df.empty or len(history_df) < 7:
            mean_v = history_df['volume_journalier'].mean() if not history_df.empty else 0.0
            return {
                "probabilite_pic": 0.0,
                "confiance_modele": 0.0,
                "pred_lin": round(mean_v, 2),
                "pred_rf": round(mean_v, 2),
                "pred_rlog": 0.0
            }
            
        # Définition du dictionnaire de labels "Pics"
        moyenne_globale = history_df['volume_journalier'].mean()
        # Seuil pic : Défini par le paramètre configurable
        seuil_pic = self.peak_multiplier * moyenne_globale if moyenne_globale > 0 else 0.0
        
        y_vol = history_df['volume_journalier'].values
        y_pic = (y_vol > seuil_pic).astype(int)
        
        X, last_rolling = self.extract_features(history_df)
        
        # Génération du Vecteur Temps Future (N+1)
        last_date = pd.to_datetime(history_df['timestamp'].iloc[-1])
        next_date = last_date + timedelta(days=1)
        
        future_df = pd.DataFrame([{'timestamp': next_date, 'volume_journalier': 0}])
        future_df['jour_index'] = len(history_df)
        future_df['day_of_week'] = next_date.dayofweek
        future_df['day_of_month'] = next_date.day
        future_df['rolling_mean'] = last_rolling
        
        features_cols = ['jour_index', 'day_of_week', 'day_of_month', 'rolling_mean'] if X.shape[1] == 4 else ['jour_index', 'day_of_week', 'day_of_month']
        X_futur = future_df[features_cols].values
        
        # == ENTRAINEMENT (Online / Fit) ==
        
        # 1. LinearRegression => Tendance (Paramètres Theta via pseudo-inverse ou Gradient)
        self.lin_reg.fit(X, y_vol)
        pred_lin = self.lin_reg.predict(X_futur)[0]
        
        # 2. RandomForest => Saisonnalités & Bruit (Noeuds d'information)
        self.rf_reg.fit(X, y_vol)
        pred_rf = self.rf_reg.predict(X_futur)[0]
        
        # 3. LogisticRegression => Risque "Pic" (Optimisation log-vraisemblance)
        if len(np.unique(y_pic)) > 1:
            self.log_reg.fit(X, y_pic)
            proba_pic = self.log_reg.predict_proba(X_futur)[0][1] * 100
        else:
            proba_pic = 0.0
            
        # == BACKTESTING INTERNE: Score R2 confiant ==
        y_pred_eval = self.rf_reg.predict(X)
        confiance = max(0, r2_score(y_vol, y_pred_eval)) * 100
        
        return {
            "probabilite_pic": round(proba_pic, 1),
            "confiance_modele": round(confiance, 1),
            "pred_lin": round(max(0, pred_lin), 2),
            "pred_rf": round(max(0, pred_rf), 2),
            "pred_rlog": round(proba_pic, 1)
        }