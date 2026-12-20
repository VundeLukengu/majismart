"""
Script unique d'évaluation du moteur prédictif MajiSmart (ai_engine.py).
Exporte les résultats sous le préfixe results_evaluation_*.csv.

Usage :
    python simulate_evaluation.py
    python simulate_evaluation.py --budget-minutes 10 --step 14
"""

import argparse
import ctypes
import os
import sys
import time
from datetime import datetime

import numpy as np
import pandas as pd
import sklearn
from joblib import Parallel, delayed
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import LinearRegression
from sklearn.metrics import (
    confusion_matrix,
    f1_score,
    mean_absolute_error,
    precision_score,
    recall_score,
    root_mean_squared_error,
)

from ai_engine import AIPredictor
from data_processor import decouper_conso_mensuelle

DEV_SEEDS = [10, 11, 12, 13, 14]
REPORT_SEEDS = [20, 21, 22, 23, 24]
START_DAY_T = 60
MONTHLY_INIT_WINDOW = 12


def get_system_ram_gb():
    """Retourne la RAM physique totale en Go."""
    try:
        if os.name == "nt":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return stat.ullTotalPhys / (1024**3)
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024**2)
    except Exception:
        pass
    return None


def load_monthly_data_txt():
    """Charge les 25 totaux mensuels de Data.txt."""
    txt_path = os.path.join(os.path.dirname(__file__), "Data.txt")
    rows = []
    with open(txt_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or "|" not in line or "Date" in line or "---" in line:
                continue
            parts = [p.strip() for p in line.split("|") if p.strip()]
            if len(parts) >= 2:
                dt = datetime.strptime(parts[0], "%d/%m/%Y")
                rows.append({
                    "timestamp": dt,
                    "year": dt.year,
                    "month": dt.month,
                    "volume_mensuel": float(parts[1]),
                })
    return pd.DataFrame(rows).sort_values("timestamp").reset_index(drop=True)


def build_daily_synthetic(monthly_df, seed):
    """Génère les 760 journées synthétiques à partir de Data.txt avec graine fixe."""
    dfs = []
    for idx, row in monthly_df.iterrows():
        df_m = decouper_conso_mensuelle(
            row["volume_mensuel"], int(row["year"]), int(row["month"]), seed=seed * 1000 + idx
        )
        df_m["volume_journalier"] = df_m["volume_journalier"].round(2)
        dfs.append(df_m)
    return pd.concat(dfs, ignore_index=True)


def _dev_worker_one_seed(monthly_df, seed, step):
    """
    Phase Développement (graines 10..14) :
    - Compare T1..T6 sur les totaux 7 j et 30 j.
    - Collecte les probabilités de pic de tendance pour figer le seuil F1.
    """
    daily = build_daily_synthetic(monthly_df, seed)
    eng = AIPredictor(peak_multiplier=1.2)
    cal = eng._prepare_calendar_df(daily)
    feat = eng._add_features(cal)

    rf_cols = [
        "day_of_week",
        "day_of_month",
        "sin_month",
        "cos_month",
        "rolling_mean_7",
        "rolling_mean_30",
        "lag_year_month_mean",
    ]
    t6_cols = ["sin_month", "cos_month", "rolling_mean_30", "lag_year_month_mean"]
    vol = feat["volume_journalier"].astype(float)

    rows = []
    trend_y_true, trend_y_proba = [], []

    for h in [7, 30]:
        target_sum = vol.rolling(window=h, min_periods=h).sum().shift(-(h - 1))
        yt_list = []
        preds = {k: [] for k in ["Ref_moy7j", "Ref_moy30j", "T1_RF_direct", "T2_RF_norm", "T3_50_T1_moy30", "T4_50_T2_moy30", "T5_RF_leaf10", "T6_Lin_direct"]}

        for t in range(START_DAY_T, len(feat) - h + 1, step):
            actual_h = float(vol.iloc[t : t + h].sum())
            m7_h = float(vol.iloc[t - 7 : t].mean()) * h
            m30_h = float(vol.iloc[t - 30 : t].mean()) * h

            # Ligne future sans fuite (variables connues à t-1)
            fut_row = eng._build_future_row(feat.iloc[:t], feat["date"].iloc[t])
            denom_fut = max(float(fut_row["rolling_mean_30"].iloc[0]) * h, 1e-6)

            valid = target_sum.iloc[: t - h + 1].notna() & feat.iloc[: t - h + 1][rf_cols].notna().all(axis=1)
            tr = feat.iloc[: t - h + 1].loc[valid]
            y_tr = target_sum.iloc[: t - h + 1].loc[valid].values

            if len(tr) >= 15:
                rf1 = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1).fit(tr[rf_cols].values, y_tr)
                p_t1 = float(rf1.predict(fut_row[rf_cols].values)[0])

                denom_tr = np.maximum(tr["rolling_mean_30"].values * h, 1e-6)
                rf2 = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=1).fit(tr[rf_cols].values, y_tr / denom_tr)
                p_t2 = float(rf2.predict(fut_row[rf_cols].values)[0]) * denom_fut

                rf5 = RandomForestRegressor(n_estimators=100, min_samples_leaf=10, random_state=42, n_jobs=1).fit(tr[rf_cols].values, y_tr)
                p_t5 = float(rf5.predict(fut_row[rf_cols].values)[0])

                lin6 = LinearRegression().fit(tr[t6_cols].values, y_tr)
                p_t6 = float(lin6.predict(fut_row[t6_cols].values)[0])
            else:
                p_t1 = p_t2 = p_t5 = p_t6 = m30_h

            yt_list.append(actual_h)
            preds["Ref_moy7j"].append(m7_h)
            preds["Ref_moy30j"].append(m30_h)
            preds["T1_RF_direct"].append(max(0.0, p_t1))
            preds["T2_RF_norm"].append(max(0.0, p_t2))
            preds["T3_50_T1_moy30"].append(0.5 * (max(0.0, p_t1) + m30_h))
            preds["T4_50_T2_moy30"].append(0.5 * (max(0.0, p_t2) + m30_h))
            preds["T5_RF_leaf10"].append(max(0.0, p_t5))
            preds["T6_Lin_direct"].append(max(0.0, p_t6))

            if h == 7:
                res_eng = AIPredictor(peak_multiplier=1.2).predict(daily.iloc[:t], compute_oos=False)
                next7_m = float(vol.iloc[t : t + 7].mean())
                prev30_m = float(vol.iloc[t - 30 : t].mean())
                trend_y_true.append(1 if next7_m > 1.2 * prev30_m else 0)
                trend_y_proba.append(float(res_eng["probabilite_pic_tendance"]) / 100.0)

        yt = np.array(yt_list)
        for cname, yp_vals in preds.items():
            yp = np.array(yp_vals)
            rows.append({
                "seed": seed,
                "horizon": h,
                "candidate": cname,
                "mae": mean_absolute_error(yt, yp),
                "rmse": root_mean_squared_error(yt, yp),
            })

    return rows, np.array(trend_y_true), np.array(trend_y_proba)


def _report_worker_one_seed(monthly_df, seed, step):
    """
    Phase Rapport (graines 20..24) : évalue AIPredictor (ai_engine.py) sur J+1, 7 j, 30 j,
    les pics de tendance et la fiabilité.
    """
    daily = build_daily_synthetic(monthly_df, seed)
    vol = daily["volume_journalier"].astype(float)

    data_h = {
        1: {"y": [], "sys": [], "ref7": [], "ref30": []},
        7: {"y": [], "sys": [], "ref7": [], "ref30": []},
        30: {"y": [], "sys": [], "ref7": [], "ref30": []},
    }
    r2_app_list, oos_comp_list = [], []
    trend_true, trend_proba = [], []

    for t in range(START_DAY_T, len(daily) - 30 + 1, step):
        past = daily.iloc[:t][["timestamp", "volume_journalier"]].copy()
        res = AIPredictor(peak_multiplier=1.2).predict(past, compute_oos=True)

        m7 = float(vol.iloc[t - 7 : t].mean())
        m30 = float(vol.iloc[t - 30 : t].mean())

        # J+1
        data_h[1]["y"].append(float(vol.iloc[t]))
        data_h[1]["sys"].append(float(res["pred_rf"]))
        data_h[1]["ref7"].append(m7)
        data_h[1]["ref30"].append(m30)

        # 7 j et 30 j
        for h, key_sys in [(7, "pred_total_7j"), (30, "pred_total_30j")]:
            data_h[h]["y"].append(float(vol.iloc[t : t + h].sum()))
            data_h[h]["sys"].append(float(res[key_sys]))
            data_h[h]["ref7"].append(m7 * h)
            data_h[h]["ref30"].append(m30 * h)

        r2_app_list.append(float(res["r2_apprentissage"]))
        if res["competence_hors_echantillon"] is not None:
            oos_comp_list.append(float(res["competence_hors_echantillon"]))

        next7_m = float(vol.iloc[t : t + 7].mean())
        trend_true.append(1 if next7_m > 1.2 * m30 else 0)
        trend_proba.append(float(res["probabilite_pic_tendance"]) / 100.0)

    horizon_rows = []
    for h in [1, 7, 30]:
        yt = np.array(data_h[h]["y"])
        mean_yt = float(np.mean(yt))
        for mname, key in [("AIPredictor", "sys"), ("Ref_moy_7j", "ref7"), ("Ref_moy_30j", "ref30")]:
            yp = np.array(data_h[h][key])
            mae = mean_absolute_error(yt, yp)
            horizon_rows.append({
                "seed": seed,
                "horizon": h,
                "model": mname,
                "n_eval": len(yt),
                "mae": mae,
                "rmse": root_mean_squared_error(yt, yp),
                "rel_error": mae / mean_yt if mean_yt > 0 else np.nan,
            })

    mae_sys_j1 = mean_absolute_error(data_h[1]["y"], data_h[1]["sys"])
    mae_ref7_j1 = mean_absolute_error(data_h[1]["y"], data_h[1]["ref7"])
    skill_wf_j1 = 1.0 - (mae_sys_j1 / mae_ref7_j1) if mae_ref7_j1 > 0 else np.nan

    conf_row = {
        "seed": seed,
        "r2_apprentissage_pct": float(np.mean(r2_app_list)),
        "competence_hors_echantillon": float(np.mean(oos_comp_list)) if oos_comp_list else np.nan,
        "competence_observee_wf_j1": skill_wf_j1,
    }
    return horizon_rows, conf_row, np.array(trend_true), np.array(trend_proba)


def evaluate_monthly_part_b(monthly_df):
    """Partie B : évaluation mensuelle sur Data.txt (12 mois initiaux, 13 mois de test)."""
    y_true, p_sys, p_prev, p_m12 = [], [], [], []
    for t in range(MONTHLY_INIT_WINDOW, len(monthly_df)):
        hist_df = monthly_df.iloc[:t]
        hist_dict = {
            (int(r["year"]), int(r["month"])): float(r["volume_mensuel"])
            for _, r in hist_df.iterrows()
        }
        cur_row = monthly_df.iloc[t]
        ty, tm = int(cur_row["year"]), int(cur_row["month"])
        y_true.append(float(cur_row["volume_mensuel"]))
        p_sys.append(AIPredictor.predict_next_month(hist_dict, target_year=ty, target_month=tm, current_ym=(ty, tm)))
        p_prev.append(float(monthly_df.iloc[t - 1]["volume_mensuel"]))
        p_m12.append(float(monthly_df.iloc[t - 12 : t]["volume_mensuel"].mean()))

    yt = np.array(y_true)
    mean_yt = float(np.mean(yt))
    rows = []
    for name, vals in [
        ("Systeme_meme_mois_an_passe", p_sys),
        ("Ref_mois_precedent", p_prev),
        ("Ref_moyenne_12_mois", p_m12),
    ]:
        yp = np.array(vals)
        mae = mean_absolute_error(yt, yp)
        rows.append({
            "model": name,
            "n_test_months": len(yt),
            "mae": mae,
            "rmse": root_mean_squared_error(yt, yp),
            "rel_error": mae / mean_yt if mean_yt > 0 else np.nan,
        })
    return pd.DataFrame(rows).sort_values("mae").reset_index(drop=True)


def summarize_report_horizons(rep_df):
    """Synthétise MAE/RMSE/erreur relative et décision MEILLEUR vs NON CONCLUANT."""
    summary_rows = []
    for h in [1, 7, 30]:
        sub = rep_df[rep_df["horizon"] == h]
        piv = sub.pivot(index="seed", columns="model", values="mae")
        sys_col = piv["AIPredictor"]
        for mname in ["AIPredictor", "Ref_moy_7j", "Ref_moy_30j"]:
            m_sub = sub[sub["model"] == mname]
            if mname == "AIPredictor":
                wins7 = int((piv["Ref_moy_7j"] - sys_col > 0).sum())
                wins30 = int((piv["Ref_moy_30j"] - sys_col > 0).sum())
                g7 = piv["Ref_moy_7j"] - sys_col
                g30 = piv["Ref_moy_30j"] - sys_col
                dec7 = "MEILLEUR" if (g7.mean() > g7.std(ddof=1) and wins7 >= 4) else "NON CONCLUANT"
                dec30 = "MEILLEUR" if (g30.mean() > g30.std(ddof=1) and wins30 >= 4) else "NON CONCLUANT"
                wins_str = f"vs7j:{wins7}/5 ({dec7}); vs30j:{wins30}/5 ({dec30})"
            else:
                wins_str = "-"
            summary_rows.append({
                "horizon": h,
                "model": mname,
                "mae_mean": float(m_sub["mae"].mean()),
                "mae_std": float(m_sub["mae"].std(ddof=1)),
                "rmse_mean": float(m_sub["rmse"].mean()),
                "rmse_std": float(m_sub["rmse"].std(ddof=1)),
                "rel_err_mean": float(m_sub["rel_error"].mean()),
                "decision": wins_str,
            })
    return pd.DataFrame(summary_rows)


def main():
    t0 = time.time()
    parser = argparse.ArgumentParser(description="Évaluation unique du moteur MajiSmart")
    parser.add_argument("--budget-minutes", type=float, default=10.0, help="Budget maximal en minutes (défaut: 10)")
    parser.add_argument("--step", type=int, default=14, help="Pas walk-forward en jours (défaut: 14, ajusté jusqu'à 28)")
    args = parser.parse_args()

    n_cpu = os.cpu_count() or 1
    n_workers = min(4, n_cpu)
    ram_gb = get_system_ram_gb()
    ram_str = f"{ram_gb:.2f} Go" if ram_gb is not None else "NON MESURÉ"

    print("=== ENVIRONNEMENT ===", flush=True)
    print(f"Heure={datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | Python={sys.version.split()[0]}", flush=True)
    print(f"pandas={pd.__version__} | numpy={np.__version__} | sklearn={sklearn.__version__}", flush=True)
    print(f"CPU={n_cpu} (workers={n_workers}) | RAM={ram_str} | Budget={args.budget_minutes:.1f} min", flush=True)
    print("Nombre total de variantes comparees dans le cycle : 14 (6 candidats T1..T6 + 2 refs + 3 rapport + 3 mensuel)", flush=True)

    monthly_df = load_monthly_data_txt()
    sample_daily = build_daily_synthetic(monthly_df, seed=10)

    t_b0 = time.perf_counter()
    AIPredictor(peak_multiplier=1.2).predict(sample_daily.iloc[:180], compute_oos=True)
    one_fit_s = time.perf_counter() - t_b0

    step = max(14, min(28, args.step))
    n_steps_est = max(1, (len(sample_daily) - START_DAY_T - 30) // step)
    projected_s = (one_fit_s * 3.0 * n_steps_est * (len(DEV_SEEDS) + len(REPORT_SEEDS))) / n_workers
    budget_s = args.budget_minutes * 60.0
    adjusted = False
    while projected_s > budget_s and step < 28:
        adjusted = True
        step = min(28, step + 7)
        n_steps_est = max(1, (len(sample_daily) - START_DAY_T - 30) // step)
        projected_s = (one_fit_s * 3.0 * n_steps_est * (len(DEV_SEEDS) + len(REPORT_SEEDS))) / n_workers

    print(f"Temps 1 entrainement complet : {one_fit_s:.3f} s | Pas retenu : {step} j | Projection : {projected_s/60.0:.2f} min (ajuste={adjusted})", flush=True)

    # --- PHASE DEVELOPPEMENT (graines 10..14) ---
    print(f"\n=== PHASE DEVELOPPEMENT (GRAINES {DEV_SEEDS}, step={step}j) ===", flush=True)
    dev_out = Parallel(n_jobs=n_workers, prefer="processes")(
        delayed(_dev_worker_one_seed)(monthly_df, s, step) for s in DEV_SEEDS
    )
    dev_rows, dev_yt_p, dev_yp_p = [], [], []
    for idx_s, (s, (r, yt_p, yp_p)) in enumerate(zip(DEV_SEEDS, dev_out), start=1):
        dev_rows.extend(r)
        dev_yt_p.append(yt_p)
        dev_yp_p.append(yp_p)
        print(f"[DEV] graine {idx_s}/{len(DEV_SEEDS)} (seed={s}) | ecoule={time.time()-t0:.1f}s", flush=True)

    dev_df = pd.DataFrame(dev_rows)
    t1_piv = dev_df[dev_df["candidate"] == "T1_RF_direct"].set_index(["seed", "horizon"])["mae"]
    dev_df["mae_t1"] = dev_df.set_index(["seed", "horizon"]).index.map(t1_piv)
    dev_df["gain_relatif"] = (dev_df["mae_t1"] - dev_df["mae"]) / dev_df["mae_t1"]

    # Moyenne des gains sur les deux horizons (7 j, 30 j) pour chaque graine
    seed_gains = dev_df.groupby(["candidate", "seed"], as_index=False)["gain_relatif"].mean()
    dev_summary = seed_gains.groupby("candidate", as_index=False).agg(
        gain_moyen=("gain_relatif", "mean"),
        ecart_type=("gain_relatif", lambda s: float(s.std(ddof=1))),
        graines_gagnantes=("gain_relatif", lambda s: int((s > 0).sum())),
    ).sort_values("gain_moyen", ascending=False).reset_index(drop=True)

    cand_only = dev_summary[~dev_summary["candidate"].str.startswith("Ref_")]
    top_row = cand_only.iloc[0]
    if (
        float(top_row["gain_moyen"]) > float(top_row["ecart_type"])
        and int(top_row["graines_gagnantes"]) >= 4
    ):
        selected_cand = str(top_row["candidate"])
    else:
        selected_cand = "T1_RF_direct"

    dev_summary["retenu"] = np.where(dev_summary["candidate"] == selected_cand, "RETENU", "-")
    dev_summary.to_csv("results_evaluation_dev_T1_T6.csv", index=False, encoding="utf-8")
    print(dev_summary.to_string(index=False, float_format=lambda x: f"{x:.4f}"), flush=True)
    print(f"[SELECTION DEV] Candidat retenu : {selected_cand}", flush=True)

    yt_dev = np.concatenate(dev_yt_p)
    yp_dev = np.concatenate(dev_yp_p)
    frozen_thr, best_f1_dev = 0.50, -1.0
    for thr in np.linspace(0.10, 0.90, 17):
        f1_v = f1_score(yt_dev, (yp_dev >= thr).astype(int), zero_division=0)
        if f1_v > best_f1_dev:
            best_f1_dev = f1_v
            frozen_thr = float(thr)
    print(f"[SELECTION DEV] Seuil pic tendance gele = {frozen_thr:.2f} (F1_dev={best_f1_dev:.3f})", flush=True)

    # --- PARTIE A : RAPPORT JOURNALIER (graines 20..24) ---
    print(f"\n=== PARTIE A : RAPPORT JOURNALIER SYNTHETIQUE (GRAINES {REPORT_SEEDS}, step={step}j) ===", flush=True)
    rep_out = Parallel(n_jobs=n_workers, prefer="processes")(
        delayed(_report_worker_one_seed)(monthly_df, s, step) for s in REPORT_SEEDS
    )
    rep_rows, conf_rows, rep_yt_p, rep_yp_p = [], [], [], []
    for idx_s, (s, (r, c, yt_p, yp_p)) in enumerate(zip(REPORT_SEEDS, rep_out), start=1):
        rep_rows.extend(r)
        conf_rows.append(c)
        rep_yt_p.append(yt_p)
        rep_yp_p.append(yp_p)
        print(f"[RAPPORT] graine {idx_s}/{len(REPORT_SEEDS)} (seed={s}) | ecoule={time.time()-t0:.1f}s", flush=True)

    rep_df = pd.DataFrame(rep_rows)
    rep_df.to_csv("results_evaluation_daily_raw.csv", index=False, encoding="utf-8")
    rep_summary = summarize_report_horizons(rep_df)
    rep_summary.to_csv("results_evaluation_daily_summary.csv", index=False, encoding="utf-8")
    print(rep_summary.to_string(index=False, float_format=lambda x: f"{x:.3f}"), flush=True)

    # --- PARTIE B : MENSUEL (Data.txt) ---
    print("\n=== PARTIE B : MENSUEL (Data.txt) ===", flush=True)
    print("[AVERTISSEMENT] evaluation exploratoire : ces 13 mois ont deja servi a orienter le choix des methodes.", flush=True)
    monthly_res = evaluate_monthly_part_b(monthly_df)
    monthly_res.to_csv("results_evaluation_monthly.csv", index=False, encoding="utf-8")
    print(monthly_res.to_string(index=False, float_format=lambda x: f"{x:.3f}"), flush=True)

    # --- PARTIE C : PICS DE TENDANCE (graines 20..24) ---
    yt_rep = np.concatenate(rep_yt_p)
    yp_rep = np.concatenate(rep_yp_p)
    yp_bin = (yp_rep >= frozen_thr).astype(int)
    tn, fp, fn, tp = confusion_matrix(yt_rep, yp_bin, labels=[0, 1]).ravel()
    peak_df = pd.DataFrame([{
        "frozen_threshold": frozen_thr,
        "n_eval": len(yt_rep),
        "n_true_peaks": int(np.sum(yt_rep)),
        "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
        "precision": precision_score(yt_rep, yp_bin, zero_division=0),
        "recall": recall_score(yt_rep, yp_bin, zero_division=0),
        "f1": f1_score(yt_rep, yp_bin, zero_division=0),
    }])
    peak_df.to_csv("results_evaluation_peaks.csv", index=False, encoding="utf-8")
    print("\n=== PARTIE C : PICS DE TENDANCE (GRAINES 20..24) ===", flush=True)
    print(peak_df.to_string(index=False, float_format=lambda x: f"{x:.3f}"), flush=True)

    # --- PARTIE D : FIABILITE (graines 20..24) ---
    conf_df = pd.DataFrame(conf_rows)
    conf_df.to_csv("results_evaluation_reliability.csv", index=False, encoding="utf-8")
    print("\n=== PARTIE D : FIABILITE PAR GRAINE & MOYENNE (GRAINES 20..24) ===", flush=True)
    print(conf_df.to_string(index=False, float_format=lambda x: f"{x:.3f}"), flush=True)
    print("\nMoyenne :", flush=True)
    print(conf_df.mean(numeric_only=True).to_frame(name="moyenne_20_24").to_string(float_format=lambda x: f"{x:.3f}"), flush=True)

    print(f"\n[OK] Termine en {time.time() - t0:.1f} s.", flush=True)
    print("\n=== LIGNES A COPIER DANS LE CODE ===", flush=True)
    print(f"TREND_PEAK_ALERT_PROBA = {frozen_thr * 100.0:.1f}", flush=True)
    print(f"Candidat retenu : {selected_cand}", flush=True)


if __name__ == "__main__":
    main()
