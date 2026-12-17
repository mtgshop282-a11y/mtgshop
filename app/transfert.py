"""Copie complète d'une base vers une autre (SQLite <-> PostgreSQL), table par table.

Utilisé par :
  - le script transferer_vers_postgres.py (mise en ligne des données) ;
  - la sauvegarde « Sauvegarder la base » quand la base est distante
    (on reconstruit un fichier SQLite à télécharger).
"""
from sqlalchemy import create_engine, inspect, select, func, text, Integer, Float, Numeric

from . import db
from . import models  # noqa: F401  (enregistre toutes les tables dans db.metadata)


def normaliser_url(url):
    # Certains hébergeurs donnent « postgres:// », refusé par SQLAlchemy 2
    if url.startswith('postgres://'):
        url = 'postgresql://' + url[len('postgres://'):]
    return url


def creer_moteur(url):
    return create_engine(normaliser_url(url), pool_pre_ping=True)


def tables_application():
    """Tables de l'application, dans l'ordre des dépendances (parents d'abord)."""
    return db.metadata.sorted_tables


def lignes_par_table(moteur):
    noms = set(inspect(moteur).get_table_names())
    resultat = {}
    with moteur.connect() as conn:
        for t in tables_application():
            resultat[t.name] = conn.execute(select(func.count()).select_from(t)).scalar() if t.name in noms else None
    return resultat


def resume(moteur):
    """Nombre de lignes et sommes des colonnes numériques de chaque table :
    sert à vérifier qu'une copie est identique à l'original."""
    noms = set(inspect(moteur).get_table_names())
    resultat = {}
    with moteur.connect() as conn:
        for t in tables_application():
            if t.name not in noms:
                continue
            colonnes_source = {c['name'] for c in inspect(moteur).get_columns(t.name)}
            nums = [c for c in t.columns if c.name in colonnes_source
                    and isinstance(c.type, (Integer, Float, Numeric))]
            exprs = [func.count()] + [func.coalesce(func.sum(c), 0) for c in nums]
            ligne = conn.execute(select(*exprs).select_from(t)).one()
            resultat[t.name] = {'lignes': ligne[0]}
            for c, v in zip(nums, ligne[1:]):
                resultat[t.name][c.name] = round(float(v), 2)
    return resultat


def copier(source, cible, exiger_cible_vide=True, taille_lot=500, journal=print):
    """Copie toutes les tables de `source` vers `cible` (moteurs SQLAlchemy).

    Les tables manquantes sont créées sur la cible. Par sécurité, la copie est
    refusée si la cible contient déjà des données (sauf exiger_cible_vide=False).
    Tout se fait dans une seule transaction : en cas d'erreur, rien n'est écrit.
    Retourne {table: nombre de lignes copiées}.
    """
    tables = tables_application()
    db.metadata.create_all(cible)

    if exiger_cible_vide:
        deja = {n: c for n, c in lignes_par_table(cible).items() if c}
        if deja:
            raise ValueError('La base de destination contient déjà des données : '
                             + ', '.join(f'{n} ({c})' for n, c in deja.items())
                             + '. Copie annulée pour ne rien écraser.')

    inspecteur = inspect(source)
    tables_source = set(inspecteur.get_table_names())
    copies = {}
    with source.connect() as src, cible.begin() as dst:
        for t in tables:
            if t.name not in tables_source:
                copies[t.name] = 0
                continue
            colonnes_source = {c['name'] for c in inspecteur.get_columns(t.name)}
            colonnes = [c for c in t.columns if c.name in colonnes_source]
            lot, total = [], 0
            for ligne in src.execute(select(*colonnes)):
                lot.append({c.key: v for c, v in zip(colonnes, ligne)})
                if len(lot) >= taille_lot:
                    dst.execute(t.insert(), lot)
                    total += len(lot)
                    lot = []
            if lot:
                dst.execute(t.insert(), lot)
                total += len(lot)
            copies[t.name] = total
            journal(f'  {t.name:<22} {total:>6} ligne(s)')

        if cible.dialect.name == 'postgresql':
            # Les numéros automatiques (id) doivent repartir après le plus grand id copié
            for t in tables:
                pk = list(t.primary_key.columns)
                if len(pk) == 1 and isinstance(pk[0].type, Integer):
                    dst.execute(text(
                        f"SELECT setval(pg_get_serial_sequence('\"{t.name}\"', '{pk[0].name}'), "
                        f"COALESCE((SELECT MAX(\"{pk[0].name}\") FROM \"{t.name}\"), 1), "
                        f"(SELECT MAX(\"{pk[0].name}\") FROM \"{t.name}\") IS NOT NULL)"))
    return copies
