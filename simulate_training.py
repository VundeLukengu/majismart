import pandas as pd
import numpy as np
from datetime import datetime
from data_processor import decouper_conso_mensuelle
from ai_engine import AIPredictor
import calendar

print("==========================================================")
print(" SIMULATION WALK-FORWARD VALIDATION (MEMOIRE REGIDESO)    ")
print("==========================================================\n")

# 1. Génération de 24 mois de données fictives (2 ans) représentant des factures
historique_mensuel = [
    2530, 2460, 2600, 2800, 3100, 3400, 3500, 3450, 3200, 2900, 2700, 2550, # Année 1 (Hausse en saison sèche)
    2580, 2500, 2650, 2850, 3150, 3450, 3550, 3500, 3250, 2950, 2750, 2600  # Année 2
]

print("1. Prétraitement : Génération du dataset journalier (Pandas)...")
dfs = []
annee_depart = 2024

for index, volume in enumerate(historique_mensuel):
    mois = (index % 12) + 1
    annee = annee_depart + (index // 12)
    df_mois = decouper_conso_mensuelle(volume, annee, mois)
    dfs.append(df_mois)

full_dataset = pd.concat(dfs, ignore_index=True)
print(f"Dataset généré : {len(full_dataset)} jours simulés avec succès.\n")

# 2. Walk-Forward Validation
print("2. Démarrage de l'apprentissage en ligne (Online Learning)")
print("Principe : Le modèle est entraîné sur une fenêtre de 0 à N jours, puis vérifie l'erreur sur N+1.")

predictor = AIPredictor()

# Paliers de tests (On s'arrête à différents jours pour voir l'évolution de la confiance)
TEST_POINTS = [30, 90, 180, 365, 500, 700]

for day_n in TEST_POINTS:
    if day_n >= len(full_dataset):
        break
    
    # 1. Extraction du contexte historique vu par le modèle à l'instant T
    past_data = full_dataset.iloc[:day_n].copy()
    
    # 2. Le modèle effectue sa prédiction pour l'instant T+1
    resultats = predictor.predict(past_data)
    
    # 3. La réalité se dévoile (Vérité terrain)
    real_next_day_vol = full_dataset.iloc[day_n]['volume_journalier']
    seuil_theorique_pic = 1.2 * past_data['volume_journalier'].mean()
    real_is_pic = "OUI" if real_next_day_vol > seuil_theorique_pic else "NON"
    
    # 4. Affichage de l'évaluation
    print(f"\n--- APRÈS {day_n} JOURS D'APPRENTISSAGE ---")
    print(f" > Prédiction Volume : {resultats['pred_rf']} L (Réel attendu: {real_next_day_vol:.1f} L)")
    print(f" > Risque de Pic IA  : {resultats['probabilite_pic']}% (Vérité: {real_is_pic})")
    print(f" > Confiance Modèle  : {resultats['confiance_modele']}% (Calage R2 des modèles croisés)")

print("\n==========================================================")
print(" Fin de la Simulation. Conclusion attendue : Plus ")
print(" l'historique grandit, plus la confiance se stabilise (R2).")
print("==========================================================")
