import numpy as np
import pandas as pd
from datetime import timedelta
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import r2_score, mean_absolute_error

# Seuil de probabilité (%) pour l'alerte de pic de tendance (7 prochains jours > 1.2 * moy 30j)
TREND_PEAK_ALERT_PROBA = 50.0


class AIPredictor:
    """
    Moteur prédictif MajiSmart :
    - Régression linéaire (tendance avec indice du jour).
    - Random Forest à 100 arbres (prévision principale J+1, totaux 7 j et 30 j).
    - Régression logistique (risque de pic journalier J+1 et pic de tendance 7 j).
    """

    def __init__(self, peak_multiplier=1.2):
        self.peak_multiplier = peak_multiplier
        self.lin_reg = LinearRegression()
        self.log_reg = LogisticRegression(class_weight="balanced", max_iter=1000)
        self.log_reg_trend = LogisticRegression(class_weight="balanced", max_iter=1000)
        self.rf_reg = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1)
        self.rf_reg_7j = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1)
        self.rf_reg_30j = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1)

    def _prepare_calendar_df(self, history_df):
        """
        Agrège les relevés par date calendaire et réindexe sur un calendrier journalier continu.
        Les jours manquants restent à NaN (aucune imputation à 0).
        """
        df = history_df.copy()
        df["date"] = pd.to_datetime(df["timestamp"]).dt.normalize()
        daily = (
            df.groupby("date", as_index=False)["volume_journalier"]
            .sum()
            .sort_values("date")
        )
        full_idx = pd.date_range(daily["date"].min(), daily["date"].max(), freq="D")
        return daily.set_index("date").reindex(full_idx).rename_axis("date").reset_index()

    def _add_features(self, cal):
        """
        Calcule les variables d'entrée à partir des jours strictement antérieurs (< i) :
        - rolling_mean_7 et rolling_mean_30 décalées d'un jour (shift(1), min_periods=1).
        - jour_index, day_of_week, day_of_month, sin_month, cos_month.
        - lag_year_month_mean : moyenne journalière du même mois l'année précédente
          (repli sur rolling_mean_30 si moins de 12 mois d'historique).
        """
        d = cal.copy()
        d["jour_index"] = np.arange(len(d), dtype=float)
        d["day_of_week"] = d["date"].dt.day_of_week.astype(float)
        d["day_of_month"] = d["date"].dt.day.astype(float)
        month = d["date"].dt.month.astype(float)
        d["sin_month"] = np.sin(2.0 * np.pi * month / 12.0)
        d["cos_month"] = np.cos(2.0 * np.pi * month / 12.0)

        vol = d["volume_journalier"].astype(float)
        shifted = vol.shift(1)
        d["rolling_mean_7"] = shifted.rolling(window=7, min_periods=1).mean()
        d["rolling_mean_30"] = shifted.rolling(window=30, min_periods=1).mean()

        d["ym"] = d["date"].dt.year * 12 + d["date"].dt.month
        month_stats = (
            d.dropna(subset=["volume_journalier"])
            .groupby("ym")["volume_journalier"]
            .mean()
            .to_dict()
        )
        lag_year = []
        for idx, row in d.iterrows():
            if idx >= 365:
                prev_ym = (row["date"].year - 1) * 12 + row["date"].month
                val = month_stats.get(prev_ym, np.nan)
                lag_year.append(val if pd.notna(val) else row["rolling_mean_30"])
            else:
                lag_year.append(row["rolling_mean_30"])
        d["lag_year_month_mean"] = lag_year
        return d

    def _build_future_row(self, cal_feat, next_date):
        """Construit le vecteur de variables pour l'horizon J+1."""
        vol = cal_feat["volume_journalier"].astype(float)
        rm7 = float(vol.iloc[-7:].mean(skipna=True))
        rm30 = float(vol.iloc[-30:].mean(skipna=True))
        if np.isnan(rm7):
            rm7 = float(vol.mean(skipna=True))
        if np.isnan(rm30):
            rm30 = rm7

        if len(cal_feat) >= 365:
            prev_ym = (next_date.year - 1) * 12 + next_date.month
            month_stats = (
                cal_feat.dropna(subset=["volume_journalier"])
                .groupby("ym")["volume_journalier"]
                .mean()
                .to_dict()
            )
            lag_yr = float(month_stats.get(prev_ym, rm30))
        else:
            lag_yr = rm30

        m_val = float(next_date.month)
        return pd.DataFrame([{
            "jour_index": float(len(cal_feat)),
            "day_of_week": float(next_date.day_of_week),
            "day_of_month": float(next_date.day),
            "sin_month": float(np.sin(2.0 * np.pi * m_val / 12.0)),
            "cos_month": float(np.cos(2.0 * np.pi * m_val / 12.0)),
            "rolling_mean_7": rm7,
            "rolling_mean_30": rm30,
            "lag_year_month_mean": lag_yr,
        }])

    def _compute_oos_skill_28d(self, train_df, rf_cols):
        """
        Calcule la compétence hors échantillon (1 - MAE_RF / MAE_moyenne_7j)
        sur les 28 derniers jours tenus à l'écart. Retourne None si moins de 60 jours.
        """
        if len(train_df) < 60:
            return None

        hist_part = train_df.iloc[:-28]
        holdout_part = train_df.iloc[-28:]

        rf_eval = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1)
        rf_eval.fit(hist_part[rf_cols].values, hist_part["volume_journalier"].values)
        pred_holdout = rf_eval.predict(holdout_part[rf_cols].values)

        y_true = holdout_part["volume_journalier"].values
        y_naive7 = holdout_part["rolling_mean_7"].values

        mae_rf = mean_absolute_error(y_true, pred_holdout)
        mae_n7 = mean_absolute_error(y_true, y_naive7)
        if mae_n7 <= 0:
            return None
        return round(float(1.0 - (mae_rf / mae_n7)), 4)

    def _predict_direct_horizon(self, cal_feat, future_row, rf_cols, horizon, rf_model):
        """
        Prévision du total des `horizon` prochains jours : moyenne à parts égales de la
        prévision directe du Random Forest et de la moyenne des 30 derniers jours
        multipliée par `horizon`.
        Cible du Random Forest au jour j = somme des jours j..j+h-1 ;
        dernière ligne d'entraînement = t - h.
        """
        vol = cal_feat["volume_journalier"].astype(float)
        rm30 = float(future_row["rolling_mean_30"].iloc[0])
        ref_h = rm30 * horizon
        target_sum = vol.rolling(window=horizon, min_periods=horizon).sum().shift(-(horizon - 1))
        valid_mask = target_sum.notna() & cal_feat[rf_cols].notna().all(axis=1)
        train_h = cal_feat.loc[valid_mask]
        if len(train_h) < 10:
            return round(max(0.0, ref_h), 2)

        rf_model.fit(train_h[rf_cols].values, target_sum.loc[valid_mask].values)
        pred_rf_h = max(0.0, float(rf_model.predict(future_row[rf_cols].values)[0]))
        return round(0.5 * pred_rf_h + 0.5 * ref_h, 2)

    @staticmethod
    def predict_next_month(monthly_data, target_year=None, target_month=None, current_ym=None):
        """
        Prévision du total du mois suivant à partir d'une série ou d'un dictionnaire
        indexé par (année, mois) :
        - Ignore le mois en cours incomplet (`current_ym`, par défaut mois calendaire courant).
        - Retourne le total du même mois l'année précédente `(target_year - 1, target_month)` s'il existe.
        - Repli sur la moyenne des mois complets disponibles sinon.
        """
        from datetime import datetime as _dt

        if current_ym is None:
            now_dt = _dt.now()
            current_ym = (now_dt.year, now_dt.month)

        ym_map = {}
        if isinstance(monthly_data, dict):
            for k, v in monthly_data.items():
                if v is not None and isinstance(k, tuple) and len(k) == 2:
                    ym_map[(int(k[0]), int(k[1]))] = float(v)
        elif isinstance(monthly_data, pd.Series):
            for idx, v in monthly_data.items():
                if pd.isna(v):
                    continue
                if isinstance(idx, tuple) and len(idx) == 2:
                    ym_map[(int(idx[0]), int(idx[1]))] = float(v)
                elif hasattr(idx, "year") and hasattr(idx, "month"):
                    ym_map[(int(idx.year), int(idx.month))] = float(v)

        # Exclure le mois en cours incomplet
        complete_map = {k: v for k, v in ym_map.items() if k != current_ym}
        if not complete_map:
            return 0.0

        if target_year is None or target_month is None:
            cur_y, cur_m = current_ym
            target_year = cur_y + (1 if cur_m == 12 else 0)
            target_month = 1 if cur_m == 12 else cur_m + 1

        prev_key = (int(target_year) - 1, int(target_month))
        if prev_key in complete_map:
            return round(max(0.0, complete_map[prev_key]), 2)
        return round(max(0.0, float(np.mean(list(complete_map.values())))), 2)

    def predict(self, history_df, compute_oos=True):
        """
        Exécute les prévisions J+1, totaux 7 j / 30 j et risques de pic.
        Entrée : DataFrame [timestamp, volume_journalier].
        """
        if history_df.empty:
            return {
                "probabilite_pic": 0.0,
                "confiance_modele": 0.0,
                "r2_apprentissage": 0.0,
                "competence_hors_echantillon": None,
                "pred_lin": 0.0,
                "pred_rf": 0.0,
                "pred_rlog": 0.0,
                "pred_total_7j": 0.0,
                "pred_total_30j": 0.0,
                "probabilite_pic_tendance": 0.0,
            }

        cal = self._prepare_calendar_df(history_df)
        cal_feat = self._add_features(cal)

        rf_cols = [
            "day_of_week",
            "day_of_month",
            "sin_month",
            "cos_month",
            "rolling_mean_7",
            "rolling_mean_30",
            "lag_year_month_mean",
        ]
        lin_cols = ["jour_index"] + rf_cols

        # Première ligne exclue automatiquement via rolling_mean_7/30 NaN (shift(1))
        valid_j1 = cal_feat.dropna(subset=["volume_journalier"] + lin_cols).copy()
        if len(valid_j1) < 7:
            mean_v = float(cal["volume_journalier"].mean(skipna=True) or 0.0)
            return {
                "probabilite_pic": 0.0,
                "confiance_modele": 0.0,
                "r2_apprentissage": 0.0,
                "competence_hors_echantillon": None,
                "pred_lin": round(mean_v, 2),
                "pred_rf": round(mean_v, 2),
                "pred_rlog": 0.0,
                "pred_total_7j": round(mean_v * 7.0, 2),
                "pred_total_30j": round(mean_v * 30.0, 2),
                "probabilite_pic_tendance": 0.0,
            }

        next_date = cal_feat["date"].iloc[-1] + timedelta(days=1)
        future_row = self._build_future_row(cal_feat, next_date)

        y_vol = valid_j1["volume_journalier"].values
        X_lin = valid_j1[lin_cols].values
        X_rf = valid_j1[rf_cols].values

        # 1. Régression linéaire (tendance)
        self.lin_reg.fit(X_lin, y_vol)
        pred_lin = float(self.lin_reg.predict(future_row[lin_cols].values)[0])

        # 2. Random Forest principal (J+1, sans jour_index)
        self.rf_reg.fit(X_rf, y_vol)
        pred_rf = float(self.rf_reg.predict(future_row[rf_cols].values)[0])

        # 3. Régression logistique (pic journalier J+1)
        moyenne_globale = float(np.mean(y_vol))
        seuil_pic = self.peak_multiplier * moyenne_globale if moyenne_globale > 0 else 0.0
        y_pic = (y_vol > seuil_pic).astype(int)
        if len(np.unique(y_pic)) > 1:
            self.log_reg.fit(X_rf, y_pic)
            proba_pic = float(self.log_reg.predict_proba(future_row[rf_cols].values)[0][1] * 100.0)
        else:
            proba_pic = 0.0

        # 4. Régression logistique (pic de tendance 7 prochains jours > 1.2 * moyenne 30 j)
        vol_series = cal_feat["volume_journalier"].astype(float)
        fut7_mean = vol_series.rolling(window=7, min_periods=7).mean().shift(-6)
        trend_mask = fut7_mean.notna() & cal_feat[rf_cols].notna().all(axis=1)
        if trend_mask.sum() >= 15:
            y_trend = (
                fut7_mean.loc[trend_mask].values
                > (self.peak_multiplier * cal_feat.loc[trend_mask, "rolling_mean_30"].values)
            ).astype(int)
            if len(np.unique(y_trend)) > 1:
                self.log_reg_trend.fit(cal_feat.loc[trend_mask, rf_cols].values, y_trend)
                proba_pic_tendance = float(
                    self.log_reg_trend.predict_proba(future_row[rf_cols].values)[0][1] * 100.0
                )
            else:
                proba_pic_tendance = 0.0
        else:
            proba_pic_tendance = 0.0

        # 5. Horizons directs 7 j et 30 j
        pred_total_7j = self._predict_direct_horizon(cal_feat, future_row, rf_cols, 7, self.rf_reg_7j)
        pred_total_30j = self._predict_direct_horizon(cal_feat, future_row, rf_cols, 30, self.rf_reg_30j)

        # 6. Fiabilité : R² d'apprentissage + compétence hors échantillon (28 derniers jours)
        y_pred_eval = self.rf_reg.predict(X_rf)
        r2_app = round(max(0.0, float(r2_score(y_vol, y_pred_eval))) * 100.0, 1)
        oos_skill = self._compute_oos_skill_28d(valid_j1, rf_cols) if compute_oos else None

        return {
            "probabilite_pic": round(proba_pic, 1),
            "confiance_modele": r2_app,
            "r2_apprentissage": r2_app,
            "competence_hors_echantillon": oos_skill,
            "pred_lin": round(max(0.0, pred_lin), 2),
            "pred_rf": round(max(0.0, pred_rf), 2),
            "pred_rlog": round(proba_pic, 1),
            "pred_total_7j": pred_total_7j,
            "pred_total_30j": pred_total_30j,
            "probabilite_pic_tendance": round(proba_pic_tendance, 1),
        }
