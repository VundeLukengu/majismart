"""
Script autonome pour la tache planifiee quotidienne de minuit sur PythonAnywhere.
A configurer dans PythonAnywhere -> Tasks -> Scheduled tasks (ex: 00:00) :
    python3.11 /home/vundelukengu/mysite/run_midnight_predictions.py
"""
import os
from datetime import datetime

os.environ.setdefault('MAJISMART_DISABLE_BG_THREAD', '1')

from app import run_daily_predictions

if __name__ == '__main__':
    started_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{started_at}] Demarrage du calcul quotidien des previsions MajiSmart...")
    try:
        processed, alerts = run_daily_predictions()
        print(f"[OK] Previsions generees pour {processed} compteur(s) actif(s), {alerts} alerte(s) de pic creee(s).")
    except Exception as exc:
        print(f"[ERREUR] Echec du calcul quotidien : {exc}")
        raise
