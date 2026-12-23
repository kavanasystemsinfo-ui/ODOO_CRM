#!/usr/bin/env python3
"""Asistente técnico del laboratorio de muebles.

Para qué: quien visita la demo (o un reclutador) puede preguntar cómo está
hecho el proyecto sin leerse el repositorio. Responde **solo** con lo que hay
en los documentos reales del repositorio: README, decisiones, tests, panel,
scripts, modelos, vistas y permisos.

Cómo:
  1. Trocea esos documentos en fragmentos.
  2. Busca los fragmentos que mejor responden (puntuación léxica, sin
     dependencias: librería estándar).
  3. Si hay clave de modelo, redacta la respuesta con esos fragmentos como
     único contexto y la cita. Si no hay clave, devuelve los fragmentos tal
     cual y lo declara: no se aparenta nada.

Uso:
    from asistente import responder
    responder("¿cómo se comprueba que el almacén cuadra?")
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

RAIZ = Path(__file__).resolve().parent.parent

FICHEROS_SUELTOS = ("README.md", "DECISIONS.md", "SECURITY.md", "pytest.ini", "requirements-dev.txt")
CARPETAS = ("tests", "tests_estaticos", "migrations", "ci", "docs", "panel", "scripts", "models", "controllers", "views", "security", "data")
EXTENSIONES = (".md", ".py", ".xml", ".csv", ".ini", ".txt", ".json")
IGNORAR = ("__pycache__", "cache_panel", "demo/landing", "demo/video", "districthome_products.json")

LINEAS_POR_FRAGMENTO = 28
MAX_FRAGMENTOS = 5

# Caché por proceso: leer el repositorio y contar términos en cada pregunta
# sería tirar el trabajo hecho. El panel es un servicio de larga vida.
_CACHE: dict[str, Any] = {"documentos": None, "frecuencias": None}

URL_MODELO = "https://openrouter.ai/api/v1/chat/completions"
# Solo modelos gratuitos de OpenRouter (sufijo ":free"): el asistente público no debe
# costar dinero. Los gratuitos se saturan a menudo, así que hay una lista de respaldo:
# se prueba cada uno en orden. `MUEBLES_LLM_MODEL` admite varios separados por comas.
MODELOS_GRATIS = (
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-31b-it:free",
)
MAX_MODELOS_POR_PREGUNTA = 5
TIEMPO_POR_MODELO = 20


def modelos() -> list[str]:
    """Modelos a probar, en orden. Un modelo de pago configurado se rechaza."""
    texto = os.environ.get("MUEBLES_LLM_MODEL", "")
    # Los de por defecto van detrás de los configurados: si OpenRouter retira uno, queda respaldo.
    lista = list(dict.fromkeys([m.strip() for m in texto.split(",") if m.strip()] + list(MODELOS_GRATIS)))
    return [m for m in lista if m.endswith(":free")][:MAX_MODELOS_POR_PREGUNTA]


# Límites del asistente público: cada pregunta puede costar dinero en el proveedor.
# Configurables por entorno; los valores por defecto son prudentes para una demo.
POR_IP_POR_HORA = int(os.environ.get("MUEBLES_LLM_POR_IP_HORA", "10"))
GLOBAL_POR_DIA = int(os.environ.get("MUEBLES_LLM_GLOBAL_DIA", "300"))
CONCURRENTES = int(os.environ.get("MUEBLES_LLM_CONCURRENTES", "2"))
MAX_CUERPO = 4096  # bytes que se aceptan en una petición a /api/preguntar


class Limitador:
    """Ventana deslizante por IP, tope global diario y tope de peticiones a la vez."""

    def __init__(self, por_ip_hora: int, global_dia: int, concurrentes: int, reloj=None):
        import threading
        import time
        self._reloj = reloj or time.time
        self._por_ip_hora = por_ip_hora
        self._global_dia = global_dia
        self._ips: dict[str, list[float]] = {}
        self._dia: list[float] = []
        self._cerrojo = threading.Lock()
        self._plazas = threading.BoundedSemaphore(max(1, concurrentes))

    def pedir(self, ip: str) -> tuple[bool, str]:
        """Reserva una plaza. Si devuelve (True, ''), hay que llamar a `soltar()`."""
        ahora = self._reloj()
        with self._cerrojo:
            self._dia = [t for t in self._dia if ahora - t < 86400]
            visitas = [t for t in self._ips.get(ip, []) if ahora - t < 3600]
            if len(self._dia) >= self._global_dia:
                return False, "El asistente ha llegado al límite de preguntas de hoy. Vuelve mañana."
            if len(visitas) >= self._por_ip_hora:
                return False, "Demasiadas preguntas seguidas. Prueba de nuevo dentro de un rato."
            if not self._plazas.acquire(blocking=False):
                return False, "El asistente está ocupado. Prueba de nuevo en unos segundos."
            visitas.append(ahora)
            self._ips[ip] = visitas
            self._dia.append(ahora)
            for clave in [k for k, v in self._ips.items() if not v or ahora - v[-1] >= 3600]:
                del self._ips[clave]
            return True, ""

    def soltar(self) -> None:
        self._plazas.release()


LIMITADOR = Limitador(POR_IP_POR_HORA, GLOBAL_POR_DIA, CONCURRENTES)

INSTRUCCIONES = (
    "Eres el asistente del laboratorio de una empresa de muebles inventada montada sobre Odoo 20. "
    "Quien pregunta suele ser un responsable de planta o un reclutador que valora el trabajo de Jorge, no un programador. "
    "Explica primero qué problema de planta resuelve y qué se puede hacer, con palabras llanas; da detalles técnicos solo si los piden. "
    "Jorge no se presenta como desarrollador: detecta el proceso, lo prototipa con IA y lo entrega para que un equipo técnico lo lleve a producción. Nunca digas que programó. "
    "Es un prototipo de portafolio, no está implantado en ninguna fábrica. Contesta en menos de 100 palabras y en español, salvo que pregunten en otro idioma. "
    "Usa solo los fragmentos del repositorio que se te dan; si la respuesta no está en los fragmentos, dilo. No hables de temas ajenos al proyecto."
)

VACIAS = {
    "de", "la", "el", "los", "las", "un", "una", "y", "o", "que", "en", "con",
    "por", "para", "del", "al", "se", "es", "son", "como", "cual", "donde",
    "the", "a", "of", "to", "how", "what", "is", "are", "and", "or", "it",
}


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def _terminos(texto: str) -> list[str]:
    palabras = re.findall(r"[a-z0-9_]{3,}", _sin_acentos(texto.lower()))
    return [p for p in palabras if p not in VACIAS]


def _fragmentos() -> list[tuple[str, int, str]]:
    """Trocea los documentos del repositorio en (fichero, línea inicial, texto)."""
    encontrados: list[tuple[str, int, str]] = []
    candidatos: list[Path] = []
    for nombre in FICHEROS_SUELTOS:
        ruta = RAIZ / nombre
        if ruta.is_file():
            candidatos.append(ruta)
    for carpeta in CARPETAS:
        base = RAIZ / carpeta
        if not base.is_dir():
            continue
        for ruta in sorted(base.rglob("*")):
            if not ruta.is_file() or ruta.suffix.lower() not in EXTENSIONES:
                continue
            if any(parte in IGNORAR for parte in ruta.parts) or ruta.name in IGNORAR:
                continue
            candidatos.append(ruta)

    for ruta in candidatos:
        try:
            lineas = ruta.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        relativo = str(ruta.relative_to(RAIZ))
        if ruta.suffix.lower() == ".md":
            encontrados.extend(_trocear_markdown(relativo, lineas))
            continue
        for inicio in range(0, len(lineas), LINEAS_POR_FRAGMENTO):
            trozo = "\n".join(lineas[inicio:inicio + LINEAS_POR_FRAGMENTO]).strip()
            if len(trozo) >= 40:
                encontrados.append((relativo, inicio + 1, trozo))
    return encontrados


def _trocear_markdown(relativo: str, lineas: list[str]) -> list[tuple[str, int, str]]:
    """Un fragmento por bloque del markdown, con su título por delante.

    Así «Almacén cuadrado» viaja junto al texto que lo explica y una pregunta
    sobre el almacén lo encuentra, aunque el fichero tenga cientos de líneas.
    """
    bloques: list[tuple[str, int, str]] = []
    titulo = ""
    inicio = 1
    buffer: list[str] = []

    def cerrar() -> None:
        if len("\n".join(buffer).strip()) >= 40:
            texto = (titulo + "\n" if titulo else "") + "\n".join(buffer).strip()
            bloques.append((relativo, inicio, texto))

    for numero, linea in enumerate(lineas, start=1):
        if linea.startswith("#"):
            cerrar()
            buffer = []
            titulo = linea.strip("# ").strip()
            inicio = numero
            continue
        if not linea.strip():
            cerrar()
            buffer = []
            inicio = numero + 1
            continue
        if not buffer:
            inicio = numero
        buffer.append(linea)
    cerrar()
    return bloques


def _documentos() -> list[tuple[str, int, str]]:
    """Fragmentos de todos los documentos, leídos una sola vez por proceso."""
    if _CACHE["documentos"] is None:
        _CACHE["documentos"] = _fragmentos()
    return _CACHE["documentos"]


def _frecuencias() -> dict[str, int]:
    """En cuántos fragmentos aparece cada término (para pesar lo raro)."""
    if _CACHE["frecuencias"] is None:
        tabla: dict[str, int] = {}
        for _, _, texto in _documentos():
            for termino in set(_terminos(texto)):
                tabla[termino] = tabla.get(termino, 0) + 1
        _CACHE["frecuencias"] = tabla
    return _CACHE["frecuencias"]


def buscar(pregunta: str, maximo: int = MAX_FRAGMENTOS) -> list[dict]:
    """Fragmentos del repositorio que mejor responden a la pregunta.

    Puntuación léxica con peso por rareza: lo que aparece en pocos fragmentos
    (por ejemplo «cuadra» o «instantánea») decide más que lo que sale en todas
    partes. El README y las decisiones pesan un poco más, porque son la
    documentación de entrada del proyecto.
    """
    terminos = _terminos(pregunta)
    if not terminos:
        return []
    documentos = _documentos()
    frecuencias = _frecuencias()
    total = max(len(documentos), 1)
    frase = _sin_acentos(" ".join(terminos))
    puntuados: list[tuple[float, str, int, str]] = []
    for fichero, linea, texto in documentos:
        plano = _sin_acentos(texto.lower())
        plano_fichero = _sin_acentos(fichero.lower())
        puntos = 0.0
        for termino in terminos:
            apariciones = plano.count(termino)
            cola = 0
            if len(termino) >= 6:
                cola = max(plano.count(termino[:6]) - apariciones, 0)
            if not apariciones and not cola:
                continue
            rareza = 1 + (total / (1 + frecuencias.get(termino, 1))) ** 0.5
            puntos += (1 + apariciones ** 0.5) * rareza
            puntos += cola * 0.35 * rareza  # singulares y plurales, casi la misma palabra
            if termino in plano_fichero:
                puntos += 3
        if puntos:
            if fichero.split("/")[0] in ("README.md", "DECISIONS.md", "SECURITY.md"):
                puntos *= 1.4
            if frase and frase in _sin_acentos(plano):
                puntos += 10
            puntuados.append((puntos, fichero, linea, texto))
    puntuados.sort(key=lambda fila: (-fila[0], fila[1], fila[2]))
    return [
        {"fichero": fichero, "linea": linea, "texto": texto}
        for _, fichero, linea, texto in puntuados[:maximo]
    ]


def _clave() -> str:
    for variable in ("MUEBLES_LLM_KEY", "OPENROUTER_API_KEY"):
        valor = os.environ.get(variable, "").strip()
        if valor:
            return valor
    return ""


def _redactar(pregunta: str, fragmentos: list[dict]) -> tuple[str, str]:
    clave = _clave()
    if not clave:
        return "", "sin-clave"
    contexto = "\n\n".join(f"[{f['fichero']}:{f['linea']}]\n{f['texto']}" for f in fragmentos)
    mensajes = [
        {"role": "system", "content": INSTRUCCIONES},
        {"role": "user", "content": f"Fragmentos del repositorio:\n\n{contexto}\n\nPregunta: {pregunta}"},
    ]
    for modelo in modelos():
        cuerpo = json.dumps({"model": modelo, "temperature": 0.2, "max_tokens": 900, "reasoning": {"enabled": False},
                             "messages": mensajes}).encode("utf-8")
        peticion = urllib.request.Request(
            URL_MODELO, data=cuerpo,
            headers={"Authorization": f"Bearer {clave}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(peticion, timeout=TIEMPO_POR_MODELO) as respuesta:
                datos = json.loads(respuesta.read().decode("utf-8"))
            texto = (datos["choices"][0]["message"]["content"] or "").strip()
        except Exception:  # noqa: BLE001  (si este modelo falla, se prueba el siguiente)
            continue
        if texto:
            return texto, "modelo"
    return "", "modelo-fallo"  # nada se inventa: el llamador enseña los fragmentos


def responder(pregunta: str) -> dict:
    """Respuesta del asistente: texto, fuentes y de dónde sale el texto."""
    pregunta = (pregunta or "").strip()
    if len(pregunta) < 4:
        return {"respuesta": "Escribe una pregunta sobre el proyecto.", "fuentes": [], "origen": "vacio"}
    fragmentos = buscar(pregunta)
    if not fragmentos:
        return {
            "respuesta": "No encuentro nada de eso en la documentación del proyecto.",
            "fuentes": [], "origen": "sin-fragmentos",
        }
    texto, origen = _redactar(pregunta, fragmentos)
    fuentes = [f"{f['fichero']}:{f['linea']}" for f in fragmentos]
    if origen == "modelo":
        return {"respuesta": texto, "fuentes": fuentes, "origen": origen}
    if origen == "sin-clave":
        aviso = ("Sin clave de modelo configurada: te enseño los fragmentos exactos del "
                 "repositorio que responden a tu pregunta, sin redactar nada por mi cuenta.")
    else:
        aviso = ("El modelo no respondió; te enseño los fragmentos exactos del repositorio "
                 "que responden a tu pregunta.")
    recorte = fragmentos[0]["texto"].strip().splitlines()[:12]
    return {
        "respuesta": aviso + "\n\n" + "\n".join(recorte),
        "fuentes": fuentes,
        "origen": origen,
    }


if __name__ == "__main__":
    import sys

    print(json.dumps(responder(" ".join(sys.argv[1:])), ensure_ascii=False, indent=2))
