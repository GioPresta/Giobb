# -*- coding: utf-8 -*-
"""
integra_distr_chan.py
=====================

Aggiunge la colonna DISTR_CHAN (presa da Tariff/TARIFF.fac) a tutti i model point
Prophet (.rpt) presenti nella cartella Modelpoint, inserendola SUBITO A DESTRA
della colonna PRODOTTO.

Struttura attesa (accanto a questo script):

    <cartella>/
        integra_distr_chan.py
        Modelpoint/   -> tutti i model point .rpt
        Tariff/       -> TARIFF.fac
        Risultati/    -> creata in automatico (model point nuovi + Excel di controllo)

PRINCIPI DI SICUREZZA
---------------------
* I file originali NON vengono mai modificati.
* I file sono letti/scritti a livello di byte (latin-1 = trasparente al 100%):
  encoding, BOM, fine riga (CRLF/LF), virgolette, spazi, righe di intestazione,
  NUMLINES, ecc. restano IDENTICI all'originale. L'unica differenza è il campo
  DISTR_CHAN inserito (e il suo tipo nella riga VARIABLE_TYPES, se presente).
* Se in TARIFF un PRODOTTO ha più DISTR_CHAN diversi lo script SI FERMA,
  stampa l'elenco e NON scrive nessun model point.
* Lo script non sceglie, non deduce e non suggerisce nessun valore: il DISTR_CHAN
  è copiato esattamente come scritto in TARIFF.fac, e il tipo in VARIABLE_TYPES
  è copiato da VARIABLE_TYPES di TARIFF.fac. Se un dato manca è un errore.
* Se un model point ha anche un solo problema (prodotto non trovato in Tariff,
  righe con numero di campi incoerente, ecc.) NON viene scritto, e il motivo è
  nell'Excel di controllo.
* Dopo la scrittura ogni file viene RILETTO dal disco e verificato con controlli
  indipendenti (anche con un secondo parser, il modulo csv di Python).

Requisiti: Python 3.8+ e openpyxl  (pip install openpyxl)
Uso:       python integra_distr_chan.py
"""

import csv
import datetime as _dt
import hashlib
import io
import os
import re
import sys
import traceback
from collections import OrderedDict, defaultdict
from pathlib import Path

# =============================================================================
# CONFIGURAZIONE
# =============================================================================
CARTELLA_MODELPOINT = "Modelpoint"
CARTELLA_TARIFF = "Tariff"
CARTELLA_RISULTATI = "Risultati"
NOME_FILE_TARIFF = "TARIFF.fac"
ESTENSIONI_MODELPOINT = (".rpt",)

COL_PRODOTTO = "PRODOTTO"
COL_DISTR = "DISTR_CHAN"

# True -> se Risultati esiste già, i vecchi .rpt e il report vengono cancellati prima
# di scrivere (evita che restino file vecchi di run precedenti).
PULISCI_RISULTATI = True

NOME_REPORT = "CHECK_DISTR_CHAN.xlsx"
NOME_LOG = "LOG_DISTR_CHAN.txt"

ENCODING_BYTE = "latin-1"  # trasparente: ogni byte -> un carattere -> stesso byte

# =============================================================================
# UTILITY DI PARSING (preservano il testo originale)
# =============================================================================
BOM_UTF8 = "\xef\xbb\xbf"  # BOM UTF-8 visto in latin-1
RE_EOL = re.compile(r"\r\n|\n|\r")
RE_MARCATORE = re.compile(r"!\s*\d*")


def leggi_testo(path):
    raw = Path(path).read_bytes()
    testo = raw.decode(ENCODING_BYTE)
    bom = ""
    if testo.startswith(BOM_UTF8):
        bom, testo = BOM_UTF8, testo[len(BOM_UTF8):]
    return raw, bom, testo


def dividi_righe(testo):
    """Lista di (contenuto, fine_riga). NON usa str.splitlines (che spezza anche su
    caratteri come \\x85 o \\x0c, alterando il file)."""
    righe, pos = [], 0
    for m in RE_EOL.finditer(testo):
        righe.append((testo[pos:m.start()], m.group()))
        pos = m.end()
    if pos < len(testo):
        righe.append((testo[pos:], ""))
    assert "".join(c + e for c, e in righe) == testo
    return righe


def dividi_campi(riga, sep):
    """Divide rispettando le virgolette. Restituisce i token GREZZI (unibili con
    sep.join per riottenere esattamente la riga) e un flag virgolette sbilanciate."""
    campi, cur, inq = [], [], False
    for ch in riga:
        if ch == '"':
            inq = not inq
            cur.append(ch)
        elif ch == sep and not inq:
            campi.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    campi.append("".join(cur))
    return campi, inq


def pulisci(tok):
    t = tok.strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        t = t[1:-1].replace('""', '"').strip()
    return t


def tra_virgolette(tok):
    t = tok.strip()
    return len(t) >= 2 and t[0] == '"' and t[-1] == '"'


def rileva_separatore(riga):
    conta = {}
    for s in (",", ";", "\t"):
        n, inq = 0, False
        for ch in riga:
            if ch == '"':
                inq = not inq
            elif ch == s and not inq:
                n += 1
        conta[s] = n
    best = max(conta, key=lambda k: conta[k])
    return best if conta[best] > 0 else ","


def descrivi_eol(righe):
    tipi = {e for _, e in righe if e}
    nomi = {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}
    return "+".join(sorted(nomi[t] for t in tipi)) or "nessuna"


def md5(b):
    return hashlib.md5(b).hexdigest()


class FileProphet:
    """Struttura di un file Prophet (.rpt o .fac) (model point o tabella)."""

    def __init__(self, path, colonne_richieste):
        self.path = Path(path)
        self.raw, self.bom, self.testo = leggi_testo(path)
        # Coda del Prophet Table Editor: dal carattere \x1a (fine file) in poi
        # ("\x1a##END##", ##COLOR##, ##FORMULA##, ... + blocco binario).
        # Non sono dati: viene copiata identica byte per byte.
        self.coda = ""
        self.errori_coda = []
        pos = self.testo.find("\x1a")
        if pos >= 0:
            self.coda = self.testo[pos:]
            if not self.coda.startswith("\x1a##END##"):
                self.errori_coda.append("Carattere di fine file \\x1a non seguito da ##END## "
                                        "(%r): struttura non riconosciuta" % self.coda[:30])
        corpo = self.testo[:pos] if pos >= 0 else self.testo
        self.righe = dividi_righe(corpo)
        self.errori = list(self.errori_coda)  # bloccanti
        self.avvisi = []      # non bloccanti
        self.idx_header = None
        self.header_attaccato = False  # True se "!NOME1,NOME2" invece di "!,NOME1"
        self.marcatore = "!"
        self.righe_esclamativo = []    # altre righe che iniziano con "!" (es. "!71")
        self.nomi = []
        self.sep = ","
        self.idx_vt = None
        self.idx_numlines = None
        self.numlines_dich = None
        self.idx_dati = []
        self.altre_dopo_header = []
        self._analizza(colonne_richieste)

    def _analizza(self, colonne_richieste):
        candidati = []
        for i, (c, _) in enumerate(self.righe):
            s = c.lstrip()
            if s.startswith("!"):
                sep = rileva_separatore(c)
                toks, _ = dividi_campi(c, sep)
                nomi = self._nomi_da_header(toks)
                if all(col in nomi for col in colonne_richieste):
                    candidati.append((i, sep, toks, nomi))
        if not candidati:
            # aiuto diagnostico: colonna presente ma con maiuscole/spazi diversi?
            self.errori.append(
                "Riga di intestazione ('!...') con colonne %s NON trovata"
                % ", ".join(colonne_richieste))
            return
        if len(candidati) > 1:
            self.errori.append("Trovate %d righe di intestazione con %s (righe %s): ambiguo"
                               % (len(candidati), colonne_richieste,
                                  [c[0] + 1 for c in candidati]))
            return
        self.idx_header, self.sep, toks, self.nomi = candidati[0]
        self.marcatore = toks[0].strip()
        self.header_attaccato = not RE_MARCATORE.fullmatch(self.marcatore)
        dup = [n for n in set(self.nomi) if self.nomi.count(n) > 1 and n != ""]
        if dup:
            self.errori.append("Colonne duplicate nell'intestazione: %s" % dup)

        for i, (c, _) in enumerate(self.righe):
            if i == self.idx_header:
                continue
            if c.strip() == "":
                continue
            toks, sbil = dividi_campi(c, self.sep)
            primo = toks[0].strip().upper()
            if primo.startswith("!"):
                self.righe_esclamativo.append(i)
                continue
            if primo == "*":
                if i < self.idx_header:
                    self.errori.append("Riga dati '*' prima dell'intestazione (riga %d)" % (i + 1))
                if sbil:
                    self.errori.append("Virgolette non bilanciate alla riga %d" % (i + 1))
                self.idx_dati.append(i)
            elif primo == "VARIABLE_TYPES":
                if self.idx_vt is not None:
                    self.errori.append("Più righe VARIABLE_TYPES")
                self.idx_vt = i
            elif primo == "NUMLINES":
                self.idx_numlines = i
                try:
                    self.numlines_dich = int(float(pulisci(toks[1])))
                except Exception:
                    self.avvisi.append("NUMLINES non leggibile alla riga %d" % (i + 1))
            elif i > self.idx_header:
                self.altre_dopo_header.append(i)

    @staticmethod
    def _nomi_da_header(toks):
        # Il primo token è il marcatore: "!" oppure "!<numero>" (es. "!4" nelle
        # tabelle Prophet = n. colonne chiave). Non è un nome di colonna.
        if RE_MARCATORE.fullmatch(toks[0].strip()):
            return [pulisci(t) for t in toks[1:]]
        return [pulisci(toks[0].strip()[1:])] + [pulisci(t) for t in toks[1:]]

    # indice del token nella riga di intestazione per la colonna n
    def tok_header(self, n):
        return n if self.header_attaccato else n + 1

    @staticmethod
    def tok_dati(n):
        return n + 1  # il token 0 è "*"

    def campi(self, i):
        return dividi_campi(self.righe[i][0], self.sep)[0]


# =============================================================================
# LETTURA TARIFF
# =============================================================================
def leggi_tariff(path_tariff, log):
    tf = FileProphet(path_tariff, [COL_PRODOTTO, COL_DISTR])
    info = {
        "file": str(path_tariff), "md5": md5(tf.raw), "errori": list(tf.errori),
        "avvisi": list(tf.avvisi), "righe_dati": 0, "mappa": OrderedDict(),
        "tipo_vt": None, "multi": {},
    }
    if tf.errori:
        return info
    n_prod = tf.nomi.index(COL_PRODOTTO)
    n_dc = tf.nomi.index(COL_DISTR)
    attesi = len(tf.nomi) + 1
    if not tf.idx_dati:
        info["errori"].append("Nessuna riga dati ('*') in TARIFF")
    if tf.idx_vt is not None:
        vt = tf.campi(tf.idx_vt)
        if len(vt) == attesi:
            info["tipo_vt"] = vt[n_dc + 1].strip()
        else:
            info["errori"].append("VARIABLE_TYPES di TARIFF ha %d campi invece di %d"
                                  % (len(vt), attesi))

    mappa = info["mappa"]  # prodotto -> OrderedDict(DISTR_CHAN come scritto -> dict)
    for i in tf.idx_dati:
        toks = tf.campi(i)
        if len(toks) != attesi:
            info["errori"].append("TARIFF riga %d: %d campi invece di %d"
                                  % (i + 1, len(toks), attesi))
            continue
        info["righe_dati"] += 1
        p_raw = toks[tf.tok_dati(n_prod)]
        d_raw = toks[tf.tok_dati(n_dc)].strip()
        p, d = pulisci(p_raw), pulisci(d_raw)
        if p == "":
            info["errori"].append("TARIFF riga %d: PRODOTTO vuoto" % (i + 1))
            continue
        if d == "":
            info["errori"].append("TARIFF riga %d: DISTR_CHAN vuoto (prodotto %s)" % (i + 1, p))
            continue
        # chiave = DISTR_CHAN esattamente come scritto: anche 1 e "1" sono diversi
        canali = mappa.setdefault(p, OrderedDict())
        if d_raw not in canali:
            canali[d_raw] = {"valore": d_raw, "pulito": d, "righe": []}
        canali[d_raw]["righe"].append(i + 1)

    for p, canali in mappa.items():
        if len(canali) > 1:
            info["multi"][p] = canali
    log("TARIFF: %d righe dati, %d prodotti distinti, %d prodotti con DISTR_CHAN diversi"
        % (info["righe_dati"], len(mappa), len(info["multi"])))
    return info


def risolvi_canale(info_tariff, prodotto):
    """-> (valore_pulito, valore_come_scritto_in_tariff, stato)  stato: OK / MANCANTE"""
    canali = info_tariff["mappa"].get(prodotto)
    if canali is None:
        return None, None, "MANCANTE"
    if len(canali) != 1:  # non può succedere: con duplicati lo script si ferma prima
        raise RuntimeError("Prodotto %s con più DISTR_CHAN" % prodotto)
    c = next(iter(canali.values()))
    return c["pulito"], c["valore"], "OK"


# =============================================================================
# ELABORAZIONE DI UN MODEL POINT
# =============================================================================
def elabora_modelpoint(path, info_tariff):
    mp = FileProphet(path, [COL_PRODOTTO])
    r = {
        "file": path.name, "path": path, "md5_in": md5(mp.raw), "bytes_in": len(mp.raw),
        "errori": list(mp.errori), "avvisi": list(mp.avvisi), "righe_file": len(mp.righe),
        "record": len(mp.idx_dati), "numlines": mp.numlines_dich, "eol": descrivi_eol(mp.righe),
        "bom": bool(mp.bom), "sep": mp.sep, "n_col_in": len(mp.nomi), "n_col_out": None,
        "pos_prodotto": None, "vt": mp.idx_vt is not None, "testo_out": None,
        "per_prodotto": OrderedDict(), "mp": mp, "inserimenti": {},
    }
    if mp.errori:
        return r
    # --- Righe "!" numeriche (formato Prophet):  1a riga "!N" = n. colonne NON chiave,
    #     intestazione "!K,..." = n. colonne chiave.  Deve valere K + N = n. colonne.
    r["conteggio"] = None
    m_k = re.fullmatch(r"!\s*(\d*)", mp.marcatore)
    k_txt = m_k.group(1) if m_k else ""
    # riga di conteggio: un numero da solo prima dell'intestazione ("57" oppure "!57")
    righe_n = [i for i in range(mp.idx_header)
               if re.fullmatch(r"\s*!?\s*\d+\s*", mp.righe[i][0])]
    altre_esc = [i for i in mp.righe_esclamativo if i < mp.idx_header and i not in righe_n]
    if altre_esc:
        r["errori"].append("Righe '!' prima dell'intestazione non riconosciute: %s"
                           % [mp.righe[i][0][:20] for i in altre_esc])
        return r
    dopo = [i for i in mp.righe_esclamativo if i > mp.idx_header]
    if dopo:
        r["errori"].append("Righe che iniziano con '!' dopo l'intestazione: %s"
                           % [i + 1 for i in dopo[:10]])
        return r
    if righe_n:
        if len(righe_n) != 1 or not k_txt:
            r["errori"].append("Righe con un numero prima dell'intestazione non riconosciute: %s"
                               % [mp.righe[i][0][:20] for i in righe_n])
            return r
        i_n = righe_n[0]
        m_n = re.fullmatch(r"(\s*!?\s*)(\d+)(\s*)", mp.righe[i_n][0])
        if not m_n:
            r["errori"].append("Riga %d '%s': attesa nella forma '!numero'"
                               % (i_n + 1, mp.righe[i_n][0][:20]))
            return r
        k, n = int(k_txt), int(m_n.group(2))
        if k + n != len(mp.nomi):
            r["errori"].append("Conteggi non coerenti: chiave '!%d' + riga %d '%d' = %d, ma le "
                               "colonne sono %d" % (k, i_n + 1, n, k + n, len(mp.nomi)))
            return r
        r["conteggio"] = {"idx": i_n, "k": k, "n_in": n, "n_out": n + 1,
                          "riga_out": m_n.group(1) + str(n + 1) + m_n.group(3)}
    if k_txt and not righe_n:
        r["errori"].append("Intestazione '%s' ma nessuna riga con il numero di colonne prima: conteggio colonne "
                           "non verificabile" % mp.marcatore)
        return r
    if k_txt and mp.nomi.index(COL_PRODOTTO) < int(k_txt):
        r["errori"].append("PRODOTTO è tra le %s colonne chiave: inserire DISTR_CHAN accanto "
                           "cambierebbe le chiavi" % k_txt)
        return r
    if COL_DISTR in mp.nomi:
        r["errori"].append("Il model point contiene già la colonna %s" % COL_DISTR)
        return r
    if mp.altre_dopo_header:
        es = ["riga %d: %r" % (i + 1, mp.righe[i][0][:60]) for i in mp.altre_dopo_header[:10]]
        r["errori"].append("%d righe dopo l'intestazione non riconosciute (né '*' né "
                           "VARIABLE_TYPES/NUMLINES): %s"
                           % (len(mp.altre_dopo_header), " | ".join(es)))
        return r
    if not mp.idx_dati:
        r["errori"].append("Nessuna riga dati ('*')")
        return r

    n_prod = mp.nomi.index(COL_PRODOTTO)
    r["pos_prodotto"] = n_prod + 1
    attesi = len(mp.nomi) + 1

    if mp.numlines_dich is not None and mp.numlines_dich != len(mp.idx_dati):
        r["avvisi"].append("NUMLINES dichiarato = %d ma record '*' = %d (già così "
                           "nell'originale, non modificato)" % (mp.numlines_dich, len(mp.idx_dati)))

    nuove = list(mp.righe)
    if r["conteggio"]:
        c = r["conteggio"]
        nuove[c["idx"]] = (c["riga_out"], mp.righe[c["idx"]][1])
    # intestazione
    toks = mp.campi(mp.idx_header)
    pos_h = mp.tok_header(n_prod) + 1
    nome_ins = COL_DISTR
    if tra_virgolette(toks[pos_h - 1]):
        nome_ins = '"%s"' % COL_DISTR
    toks.insert(pos_h, nome_ins)
    nuove[mp.idx_header] = (mp.sep.join(toks), mp.righe[mp.idx_header][1])
    r["inserimenti"][mp.idx_header] = pos_h

    # VARIABLE_TYPES
    if mp.idx_vt is not None:
        vt = mp.campi(mp.idx_vt)
        if len(vt) != attesi:
            r["errori"].append("VARIABLE_TYPES ha %d campi, intestazione %d colonne: "
                               "disallineato" % (len(vt), len(mp.nomi)))
            return r
        if not info_tariff["tipo_vt"]:
            r["errori"].append("Il model point ha VARIABLE_TYPES ma TARIFF.fac non ha "
                               "VARIABLE_TYPES con il tipo di %s" % COL_DISTR)
            return r
        pos_vt = n_prod + 2
        vt.insert(pos_vt, info_tariff["tipo_vt"])
        nuove[mp.idx_vt] = (mp.sep.join(vt), mp.righe[mp.idx_vt][1])
        r["inserimenti"][mp.idx_vt] = pos_vt

    # righe dati
    pos_d = mp.tok_dati(n_prod) + 1
    for i in mp.idx_dati:
        toks = mp.campi(i)
        if len(toks) != attesi:
            r["errori"].append("Riga %d: %d campi invece di %d" % (i + 1, len(toks), attesi))
            continue
        p_raw = toks[pos_d - 1]
        p = pulisci(p_raw)
        stat = r["per_prodotto"].setdefault(p, {"righe": 0, "valore": None, "stato": None,
                                                "prima_riga": i + 1})
        stat["righe"] += 1
        if p == "":
            r["errori"].append("Riga %d: PRODOTTO vuoto" % (i + 1))
            stat["stato"] = "VUOTO_MP"
            val_out = ""
        else:
            val, raw, stato = risolvi_canale(info_tariff, p)
            stat["stato"] = stato
            if stato == "OK":
                val_out = raw  # esattamente come scritto in TARIFF.fac
                stat["valore"] = raw
            else:
                val_out = ""
        toks.insert(pos_d, val_out)
        nuove[i] = (mp.sep.join(toks), mp.righe[i][1])
        r["inserimenti"][i] = pos_d

    # errori/avvisi aggregati per prodotto
    for p, s in r["per_prodotto"].items():
        if s["stato"] == "MANCANTE":
            r["errori"].append("Prodotto '%s' NON presente in TARIFF (record: %d)"
                               % (p, s["righe"]))

    r["n_col_out"] = len(mp.nomi) + 1
    r["testo_out"] = mp.bom + "".join(c + e for c, e in nuove) + mp.coda
    return r


# =============================================================================
# VERIFICA INDIPENDENTE DEL FILE SCRITTO
# =============================================================================
def verifica_output(r, path_out, info_tariff):
    """Rilegge il file dal disco ed esegue i controlli. -> lista (id, descrizione, esito, dettaglio)"""
    mp = r["mp"]
    ck = []

    def add(cid, desc, ok, det=""):
        ck.append((cid, desc, "OK" if ok else "KO", det))

    raw_out = Path(path_out).read_bytes()
    r["md5_out"] = md5(raw_out)
    r["bytes_out"] = len(raw_out)
    testo_out = raw_out.decode(ENCODING_BYTE)

    add("V01", "File su disco identico a quanto generato in memoria",
        testo_out == r["testo_out"])

    bom_out = testo_out.startswith(BOM_UTF8)
    add("V02", "BOM preservato", bom_out == bool(mp.bom),
        "in=%s out=%s" % (bool(mp.bom), bom_out))
    corpo = testo_out[len(BOM_UTF8):] if bom_out else testo_out
    pos = corpo.find("\x1a")
    coda_out = corpo[pos:] if pos >= 0 else ""
    corpo = corpo[:pos] if pos >= 0 else corpo
    add("V20", "Coda Prophet Table Editor (da \\x1a##END## in poi) identica byte per byte",
        coda_out == mp.coda, "%d byte" % len(mp.coda) if mp.coda else "assente nell'originale")
    righe_out = dividi_righe(corpo)

    add("V03", "Stesso numero di righe del file originale",
        len(righe_out) == len(mp.righe), "in=%d out=%d" % (len(mp.righe), len(righe_out)))
    if len(righe_out) != len(mp.righe):
        return ck

    eol_ok = all(a[1] == b[1] for a, b in zip(mp.righe, righe_out))
    add("V04", "Fine riga (CRLF/LF) identici riga per riga, incl. ultima riga", eol_ok,
        r["eol"])

    # V05: rimuovendo il campo inserito si riottiene ESATTAMENTE la riga originale;
    # le righe non toccate sono identiche carattere per carattere.
    diff_mod, diff_nonmod = [], []
    for i, ((c_in, _), (c_out, _)) in enumerate(zip(mp.righe, righe_out)):
        if i in r["inserimenti"]:
            t, _ = dividi_campi(c_out, mp.sep)
            del t[r["inserimenti"][i]]
            if mp.sep.join(t) != c_in:
                diff_mod.append(i + 1)
        elif r.get("conteggio") and i == r["conteggio"]["idx"]:
            continue
        elif c_in != c_out:
            diff_nonmod.append(i + 1)
    add("V05", "Righe non modificate identiche all'originale (intestazioni, NUMLINES, ecc.)",
        not diff_nonmod, ("righe diverse: %s" % diff_nonmod[:20]) if diff_nonmod else "")
    add("V06", "Righe modificate = originale + solo il campo DISTR_CHAN (nessun altro byte cambiato)",
        not diff_mod, ("righe diverse: %s" % diff_mod[:20]) if diff_mod else
        "%d righe verificate" % len(r["inserimenti"]))

    # Secondo parser indipendente: modulo csv
    def csv_split(s):
        return next(csv.reader(io.StringIO(s), delimiter=mp.sep, quotechar='"'))

    h = csv_split(righe_out[mp.idx_header][0])
    h_n = [x.strip() for x in h]
    if mp.header_attaccato:
        h_n[0] = h_n[0].lstrip("!").strip()
        nomi_out = h_n
    else:
        nomi_out = h_n[1:]
    ok_pos = (COL_PRODOTTO in nomi_out and COL_DISTR in nomi_out and
              nomi_out.index(COL_DISTR) == nomi_out.index(COL_PRODOTTO) + 1)
    add("V07", "DISTR_CHAN è immediatamente a destra di PRODOTTO (parser csv)", ok_pos,
        "PRODOTTO col %s, DISTR_CHAN col %s" % (
            nomi_out.index(COL_PRODOTTO) + 1 if COL_PRODOTTO in nomi_out else "-",
            nomi_out.index(COL_DISTR) + 1 if COL_DISTR in nomi_out else "-"))
    add("V08", "DISTR_CHAN presente una sola volta", nomi_out.count(COL_DISTR) == 1)
    ord_ok = [n for n in nomi_out if n != COL_DISTR] == mp.nomi
    add("V09", "Ordine e nomi delle altre colonne invariati", ord_ok)
    add("V10", "Numero colonne = originale + 1", len(nomi_out) == len(mp.nomi) + 1,
        "in=%d out=%d" % (len(mp.nomi), len(nomi_out)))

    attesi = len(nomi_out) + 1
    i_p = nomi_out.index(COL_PRODOTTO) + 1 if ok_pos else None
    i_d = nomi_out.index(COL_DISTR) + 1 if ok_pos else None
    n_campi_ko, val_ko, mancanti_out = [], [], []
    conteggio_out = defaultdict(int)
    for i in mp.idx_dati:
        t = csv_split(righe_out[i][0])
        if len(t) != attesi:
            n_campi_ko.append(i + 1)
            continue
        if i_p is None:
            continue
        p = t[i_p].strip()
        d = t[i_d].strip()
        conteggio_out[p] += 1
        val, _, stato = risolvi_canale(info_tariff, p)
        if stato == "OK":
            if d != val:
                val_ko.append("riga %d: %s -> %s (atteso %s)" % (i + 1, p, d, val))
        else:
            mancanti_out.append(i + 1)
    add("V11", "Tutte le righe dati hanno il numero corretto di campi (parser csv)",
        not n_campi_ko, ("righe: %s" % n_campi_ko[:20]) if n_campi_ko else
        "%d righe" % len(mp.idx_dati))
    add("V12", "Ogni riga ha il DISTR_CHAN corretto rispetto a TARIFF (ricalcolato)",
        not val_ko, "; ".join(val_ko[:10]))
    add("V13", "Nessuna riga senza DISTR_CHAN risolto", not mancanti_out,
        ("righe: %s" % mancanti_out[:20]) if mancanti_out else "")
    cnt_in = {p: s["righe"] for p, s in r["per_prodotto"].items()}
    add("V14", "Conteggio record per prodotto identico input/output",
        dict(conteggio_out) == cnt_in)
    add("V15", "Numero record '*' identico input/output",
        sum(conteggio_out.values()) == len(mp.idx_dati),
        "in=%d out=%d" % (len(mp.idx_dati), sum(conteggio_out.values())))

    if mp.idx_vt is not None:
        vt = csv_split(righe_out[mp.idx_vt][0])
        ok_vt = len(vt) == attesi and (i_d is None or vt[i_d].strip() == info_tariff["tipo_vt"])
        add("V16", "VARIABLE_TYPES allineato e con il tipo di DISTR_CHAN uguale a TARIFF", ok_vt,
            "tipo=%s" % info_tariff["tipo_vt"])
    if mp.idx_numlines is not None:
        add("V17", "NUMLINES invariato", mp.righe[mp.idx_numlines] == righe_out[mp.idx_numlines])

    if r.get("conteggio"):
        c = r["conteggio"]
        riga = righe_out[c["idx"]][0]
        m = re.fullmatch(r"\s*!?\s*(\d+)\s*", riga)
        ok_c = bool(m) and int(m.group(1)) == c["n_in"] + 1 and c["k"] + int(m.group(1)) == len(nomi_out)
        add("V19", "Riga conteggio colonne aggiornata: chiave + non chiave = colonne output", ok_c,
            "%d -> %s  (chiave %d + %s = %d colonne)" % (c["n_in"], riga.strip(), c["k"],
                                                         m.group(1) if m else "?", len(nomi_out)))
    atteso_bytes = r["bytes_in"] + (len(r["conteggio"]["riga_out"]) - len(mp.righe[r["conteggio"]["idx"]][0])
                                     if r.get("conteggio") else 0) + sum(
        len(dividi_campi(righe_out[i][0], mp.sep)[0][pos]) + len(mp.sep)
        for i, pos in r["inserimenti"].items())
    add("V18", "Dimensione file = originale + soli byte inseriti", atteso_bytes == len(raw_out),
        "in=%d out=%d atteso=%d" % (r["bytes_in"], len(raw_out), atteso_bytes))
    return ck


# =============================================================================
# REPORT EXCEL
# =============================================================================
def scrivi_report(path_xlsx, ctx):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    VERDE = PatternFill("solid", fgColor="C6EFCE")
    ROSSO = PatternFill("solid", fgColor="FFC7CE")
    GIALLO = PatternFill("solid", fgColor="FFEB9C")
    TESTA = PatternFill("solid", fgColor="1F3864")
    BIANCO = Font(color="FFFFFF", bold=True)

    wb = Workbook()

    def foglio(nome, intest, righe, col_esito=None):
        ws = wb.create_sheet(nome)
        ws.append(intest)
        for c in ws[1]:
            c.fill, c.font = TESTA, BIANCO
            c.alignment = Alignment(wrap_text=True, vertical="center")
        for rr in righe:
            ws.append(list(rr))
        if col_esito is not None:
            for row in ws.iter_rows(min_row=2):
                v = str(row[col_esito].value or "")
                f = (VERDE if v in ("OK", "SCRITTO") else
                     ROSSO if v in ("KO", "ERRORE", "NON SCRITTO", "MANCANTE", "MULTI", "VUOTO")
                     else GIALLO if v else None)
                if f:
                    row[col_esito].fill = f
        for i, col in enumerate(ws.columns, 1):
            w = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[get_column_letter(i)].width = min(max(10, w + 2), 90)
        ws.freeze_panes = "A2"
        if ws.max_row > 1:
            ws.auto_filter.ref = ws.dimensions
        return ws

    # --- ESITO
    ws = wb.active
    ws.title = "ESITO"
    ok = ctx["esito_ok"]
    ws["A1"] = "ESITO COMPLESSIVO"
    ws["B1"] = "TUTTO OK" if ok else "ATTENZIONE: CI SONO ERRORI"
    ws["B1"].fill = VERDE if ok else ROSSO
    ws["A1"].font = ws["B1"].font = Font(bold=True, size=14)
    info = [
        ("Data esecuzione", ctx["ora"]),
        ("Cartella", ctx["base"]),
        ("File TARIFF", ctx["tariff"]["file"]),
        ("MD5 TARIFF", ctx["tariff"]["md5"]),
        ("Righe dati TARIFF", ctx["tariff"]["righe_dati"]),
        ("Prodotti distinti TARIFF", len(ctx["tariff"]["mappa"])),
        ("Prodotti TARIFF con più DISTR_CHAN", len(ctx["tariff"]["multi"])),
        ("Model point trovati", len(ctx["risultati"])),
        ("Model point scritti", sum(1 for r in ctx["risultati"] if r.get("scritto"))),
        ("Model point NON scritti", sum(1 for r in ctx["risultati"] if not r.get("scritto"))),
        ("Controlli eseguiti", len(ctx["controlli"])),
        ("Controlli KO", sum(1 for c in ctx["controlli"] if c[3] == "KO")),
        ("Errori bloccanti", sum(1 for a in ctx["anomalie"] if a[1] == "ERRORE")),
        ("Avvisi", sum(1 for a in ctx["anomalie"] if a[1] == "AVVISO")),
        ("Tipo DISTR_CHAN in VARIABLE_TYPES di TARIFF", ctx["tariff"]["tipo_vt"] or "assente"),
    ]
    if ctx.get("fermato"):
        info.insert(0, ("ELABORAZIONE FERMATA", ctx["fermato"]))
    for i, (k, v) in enumerate(info, 3):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws.cell(row=i, column=2, value=v)
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 90

    foglio("Riepilogo_File",
           ["File", "Esito", "Scritto", "Record '*'", "NUMLINES", "Righe file", "Colonne in",
            "Colonne out", "Pos. PRODOTTO", "Fine riga", "BOM", "Separatore",
            "VARIABLE_TYPES", "Prodotti distinti", "N. errori", "N. avvisi", "Controlli KO",
            "Byte in", "Byte out", "MD5 in", "MD5 out"],
           [(r["file"], r["esito"], "SCRITTO" if r.get("scritto") else "NON SCRITTO",
             r["record"], r["numlines"], r["righe_file"], r["n_col_in"], r["n_col_out"],
             r["pos_prodotto"], r["eol"], "SI" if r["bom"] else "NO", repr(r["sep"]),
             "SI" if r["vt"] else "NO", len(r["per_prodotto"]), len(r["errori"]),
             len(r["avvisi"]), r.get("ck_ko", ""), r["bytes_in"], r.get("bytes_out"),
             r["md5_in"], r.get("md5_out")) for r in ctx["risultati"]], col_esito=1)

    foglio("Controlli", ["File", "ID", "Controllo", "Esito", "Dettaglio"],
           ctx["controlli"], col_esito=3)

    foglio("Anomalie", ["File", "Gravità", "Descrizione"], ctx["anomalie"], col_esito=1)

    righe_m = []
    for p, canali in ctx["tariff"]["mappa"].items():
        valori = [c["valore"] for c in canali.values()]
        righe_m.append((p, " | ".join(valori), len(canali),
                        sum(len(c["righe"]) for c in canali.values()),
                        "OK" if len(canali) == 1 else "MULTI",
                        "SI" if p in ctx["prodotti_usati"] else "NO"))
    foglio("Mappa_Tariff", ["PRODOTTO", "DISTR_CHAN", "N. canali distinti", "Righe in TARIFF",
                            "Stato", "Usato nei MP"], righe_m, col_esito=4)

    righe_multi = []
    for p, canali in ctx["tariff"]["multi"].items():
        for c in canali.values():
            righe_multi.append((p, c["valore"], len(c["righe"]),
                                ", ".join(map(str, c["righe"]))))
    foglio("Duplicati_Tariff", ["PRODOTTO", "DISTR_CHAN", "N. righe TARIFF",
                                "Righe TARIFF (n. riga nel file)"], righe_multi)

    det = []
    for r in ctx["risultati"]:
        for p, s in r["per_prodotto"].items():
            det.append((r["file"], p, s["righe"], s["valore"] if s["valore"] is not None else "",
                        s["stato"], s["prima_riga"]))
    foglio("Dettaglio_Prodotti", ["File", "PRODOTTO", "N. record", "DISTR_CHAN assegnato",
                                  "Stato", "Prima riga"], det, col_esito=4)

    manc = sorted({(p, f) for r in ctx["risultati"] for p, s in r["per_prodotto"].items()
                   if s["stato"] in ("MANCANTE", "VUOTO_MP") for f in [r["file"]]})
    foglio("Prodotti_Non_Trovati", ["PRODOTTO", "File"], manc)

    wb.save(path_xlsx)


# =============================================================================
# MAIN
# =============================================================================
def trova_cartella(base, nome):
    for d in base.iterdir():
        if d.is_dir() and d.name.lower() == nome.lower():
            return d
    return None


def main():
    base = Path(__file__).resolve().parent
    ora = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_righe = []

    def log(msg):
        print(msg)
        log_righe.append(msg)

    log("=" * 70)
    log("Integrazione %s nei model point - %s" % (COL_DISTR, ora))
    log("Cartella: %s" % base)

    try:
        import openpyxl  # noqa: F401
    except ImportError:
        log("ERRORE: manca openpyxl. Installalo con:  pip install openpyxl")
        return 2

    d_mp = trova_cartella(base, CARTELLA_MODELPOINT)
    d_tf = trova_cartella(base, CARTELLA_TARIFF)
    if d_mp is None or d_tf is None:
        log("ERRORE: servono le cartelle '%s' e '%s' accanto allo script."
            % (CARTELLA_MODELPOINT, CARTELLA_TARIFF))
        return 2

    tariff_files = [f for f in d_tf.iterdir() if f.is_file() and f.name.lower() == NOME_FILE_TARIFF.lower()]
    if len(tariff_files) != 1:
        log("ERRORE: in '%s' deve esserci esattamente un file %s (trovati: %s)"
            % (d_tf.name, NOME_FILE_TARIFF, [f.name for f in d_tf.iterdir()]))
        return 2

    mp_files = sorted([f for f in d_mp.iterdir()
                       if f.is_file() and f.suffix.lower() in ESTENSIONI_MODELPOINT
                       and not f.name.startswith(("~", "."))], key=lambda f: f.name.lower())
    if not mp_files:
        log("ERRORE: nessun model point %s in '%s'" % (ESTENSIONI_MODELPOINT, d_mp.name))
        return 2
    log("Model point trovati: %d" % len(mp_files))

    d_out = base / CARTELLA_RISULTATI
    d_out.mkdir(exist_ok=True)
    if d_out.resolve() in (d_mp.resolve(), d_tf.resolve()):
        log("ERRORE: la cartella risultati coincide con una cartella di input")
        return 2
    if PULISCI_RISULTATI:
        for f in d_out.iterdir():
            if f.is_file() and (f.suffix.lower() in ESTENSIONI_MODELPOINT
                                or f.name in (NOME_REPORT, NOME_LOG) or f.name.endswith(".tmp")):
                f.unlink()

    tariff = leggi_tariff(tariff_files[0], log)
    anomalie, controlli = [], []
    for e in tariff["errori"]:
        anomalie.append(("TARIFF", "ERRORE", e))
    for a in tariff["avvisi"]:
        anomalie.append(("TARIFF", "AVVISO", a))
    for p, canali in tariff["multi"].items():
        anomalie.append(("TARIFF", "ERRORE", "Prodotto '%s' con %d DISTR_CHAN diversi: %s"
                         % (p, len(canali), [c["valore"] for c in canali.values()])))

    # ---- STOP: duplicati o errori in TARIFF -> nessun model point viene scritto
    if tariff["multi"] or tariff["errori"]:
        log("")
        log("!" * 70)
        log("ELABORAZIONE FERMATA - NESSUN MODEL POINT SCRITTO")
        log("!" * 70)
        if tariff["multi"]:
            log("Prodotti con DISTR_CHAN diversi in %s: %d" % (NOME_FILE_TARIFF, len(tariff["multi"])))
            log("%-25s %-15s %s" % ("PRODOTTO", "DISTR_CHAN", "RIGHE TARIFF"))
            for p, canali in tariff["multi"].items():
                for c in canali.values():
                    log("%-25s %-15s %s" % (p, c["valore"], ", ".join(map(str, c["righe"]))))
        if tariff["errori"]:
            log("Errori in %s:" % NOME_FILE_TARIFF)
            for e in tariff["errori"]:
                log("  - %s" % e)
        motivo = ("%d prodotti con DISTR_CHAN diversi, %d errori in TARIFF"
                  % (len(tariff["multi"]), len(tariff["errori"])))
        ctx = {"ora": ora, "base": str(base), "tariff": tariff, "risultati": [],
               "controlli": [], "anomalie": anomalie, "esito_ok": False,
               "prodotti_usati": set(), "fermato": motivo}
        scrivi_report(d_out / NOME_REPORT, ctx)
        log("Report: %s" % (d_out / NOME_REPORT))
        (d_out / NOME_LOG).write_text("\n".join(log_righe), encoding="utf-8")
        return 1

    risultati = []
    prodotti_usati = set()

    for f in mp_files:
        try:
            r = elabora_modelpoint(f, tariff)
        except Exception as ex:
            r = {"file": f.name, "errori": ["Eccezione: %s" % ex], "avvisi": [],
                 "per_prodotto": {}, "record": "", "numlines": "", "righe_file": "",
                 "n_col_in": "", "n_col_out": "", "pos_prodotto": "", "eol": "", "bom": False,
                 "sep": "", "vt": False, "bytes_in": "", "md5_in": "", "testo_out": None}
            log(traceback.format_exc())
        prodotti_usati.update(r["per_prodotto"])

        scrivibile = r["testo_out"] is not None and not r["errori"]
        r["scritto"] = False
        if scrivibile:
            out = d_out / f.name
            tmp = d_out / (f.name + ".tmp")
            tmp.write_bytes(r["testo_out"].encode(ENCODING_BYTE))
            os.replace(tmp, out)
            r["scritto"] = True
            try:
                ck = verifica_output(r, out, tariff)
            except Exception as ex:
                ck = [("V99", "Verifica completata senza eccezioni", "KO", str(ex))]
            r["ck_ko"] = sum(1 for c in ck if c[2] == "KO")
            for c in ck:
                controlli.append((f.name,) + c)
            if r["ck_ko"]:
                # un file che non supera le verifiche non deve restare in Risultati
                (d_out / f.name).unlink()
                r["scritto"] = False
                r["errori"].append("Verifica post-scrittura fallita (%d controlli KO): file rimosso"
                                   % r["ck_ko"])
        r["esito"] = "ERRORE" if r["errori"] else ("AVVISO" if r["avvisi"] else "OK")
        for e in r["errori"]:
            anomalie.append((f.name, "ERRORE", e))
        for a in r["avvisi"]:
            anomalie.append((f.name, "AVVISO", a))
        log("%-45s %-7s %s  (record: %s, errori: %d, avvisi: %d)"
            % (f.name, r["esito"], "scritto" if r["scritto"] else "NON SCRITTO",
               r["record"], len(r["errori"]), len(r["avvisi"])))
        for e in r["errori"][:5]:
            log("     - %s" % e)
        risultati.append(r)

    esito_ok = (all(r["scritto"] and not r["errori"] for r in risultati)
                and all(c[3] == "OK" for c in controlli))
    ctx = {"ora": ora, "base": str(base), "tariff": tariff, "risultati": risultati,
           "controlli": controlli, "anomalie": anomalie, "esito_ok": esito_ok,
           "prodotti_usati": prodotti_usati}
    scrivi_report(d_out / NOME_REPORT, ctx)
    log("-" * 70)
    log("ESITO: %s" % ("TUTTO OK" if esito_ok else "CI SONO ERRORI/ANOMALIE - vedi " + NOME_REPORT))
    log("Report: %s" % (d_out / NOME_REPORT))
    (d_out / NOME_LOG).write_text("\n".join(log_righe), encoding="utf-8")
    return 0 if esito_ok else 1


if __name__ == "__main__":
    codice = main()
    if os.name == "nt" and sys.stdin and sys.stdin.isatty():
        input("\nPremi INVIO per chiudere...")
    sys.exit(codice)
