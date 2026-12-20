import random
import calendar
import pandas as pd
from datetime import datetime

def decouper_conso_mensuelle(total_mois, annee, mois, seed=None):
    """
    Découpe un total mensuel de consommation en distribution journalière
    en tenant compte du vrai calendrier (28, 29, 30, 31 jours).
    Retourne un DataFrame pandas avec timestamp.
    """
    nb_jours = calendar.monthrange(annee, mois)[1]
    rng = random.Random(seed) if seed is not None else random
    
    # Génération de coefficients pseudo-aléatoires plus réalistes (Gaussienne centrée sur 1.0)
    coefficients = [max(0.3, rng.gauss(1.0, 0.4)) for _ in range(nb_jours)]
    somme_coefs = sum(coefficients)
    
    # Ajustement mathématique pour respecter le total_mois au litre près
    conso_journaliere = [(c / somme_coefs) * total_mois for c in coefficients]
    
    # Création de l'index des dates
    dates = [datetime(annee, mois, jour) for jour in range(1, nb_jours + 1)]
    
    # Retourner un DataFrame prêt pour l'IA
    return pd.DataFrame({
        'timestamp': dates,
        'volume_journalier': conso_journaliere
    })
