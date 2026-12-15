import hashlib
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from google import genai
from google.genai import errors, types

from config import MODELOS_OPERATIVOS, TIMEOUT_GEMINI_SEG

_LOCK_POOL = threading.Lock()
_COOLDOWN_KEYS: Dict[str, float] = {}
_CACHE_RESPUESTAS: Dict[str, Tuple[float, str, str]] = {}
_STATS_TOKENS = {"llamadas": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0}


def descubrir_api_keys() -> List[str]:
    indexadas: List[Tuple[int, str]] = []
    for nombre_var, valor in os.environ.items():
        val = str(valor or "").strip()
        if not val:
            continue
        if nombre_var == "GEMINI_API_KEY":
            indexadas.append((1, val))
        elif re.fullmatch(r"GEMINI_API_KEY_\d+", nombre_var):
            idx = int(nombre_var.split("_")[-1])
            indexadas.append((idx, val))

    indexadas.sort(key=lambda par: par[0])
    keys = [val for _, val in indexadas]

    csv_extra = os.environ.get("GEMINI_API_KEYS", "")
    for trozo in re.split(r"[,;\s]+", csv_extra):
        if trozo.strip():
            keys.append(trozo.strip())

    return list(dict.fromkeys(keys))


def obtener_estadisticas_tokens() -> Dict[str, int]:
    with _LOCK_POOL:
        return dict(_STATS_TOKENS)


def _registrar_uso(resp: Any) -> None:
    meta = getattr(resp, "usage_metadata", None)
    if not meta:
        return
    with _LOCK_POOL:
        _STATS_TOKENS["llamadas"] += 1
        _STATS_TOKENS["tokens_in"] += int(getattr(meta, "prompt_token_count", 0) or 0)
        _STATS_TOKENS["tokens_out"] += int(getattr(meta, "candidates_token_count", 0) or 0)


def _llamar_sync(api_key: str, modelo: str, prompt: str, schema_cls: Any = None) -> str:
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=TIMEOUT_GEMINI_SEG * 1000))
    cfg_kwargs: Dict[str, Any] = {"temperature": 0.15}
    if schema_cls is not None:
        cfg_kwargs["response_mime_type"] = "application/json"
        cfg_kwargs["response_schema"] = schema_cls

    resp = client.models.generate_content(
        model=modelo,
        contents=prompt,
        config=types.GenerateContentConfig(**cfg_kwargs),
    )
    _registrar_uso(resp)
    return resp.text or ""


def consultar_gemini_con_pool(
    prompt: str,
    schema_cls: Any = None,
    clave_cache: str = "",
    ttl_cache_seg: int = 1800,
    log_fn: Optional[Any] = None,
) -> Tuple[str, str]:
    keys = descubrir_api_keys()
    if not keys:
        raise RuntimeError("No se detectó ninguna variable GEMINI_API_KEY* en el entorno.")

    hash_prompt = clave_cache or hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    ahora = time.monotonic()

    with _LOCK_POOL:
        cached = _CACHE_RESPUESTAS.get(hash_prompt)
        if cached and cached[0] > ahora:
            _STATS_TOKENS["cache_hits"] += 1
            return cached[1], f"{cached[2]} (caché)"

    keys_ordenadas = sorted(keys, key=lambda k: 0 if _COOLDOWN_KEYS.get(k, 0.0) <= ahora else 1)
    ultimo_error: Optional[Exception] = None

    for api_key in keys_ordenadas:
        idx_real = keys.index(api_key) + 1
        espera_cd = _COOLDOWN_KEYS.get(api_key, 0.0) - time.monotonic()
        if espera_cd > 0 and len(keys_ordenadas) > 1:
            continue

        for modelo in MODELOS_OPERATIVOS:
            reintentos_503 = 2 if len(keys_ordenadas) == 1 else 1
            for r_idx in range(reintentos_503):
                try:
                    if log_fn:
                        log_fn(f"[GEMINI POOL] Consultando {modelo} (Key #{idx_real}/{len(keys)})...")
                    # El SDK ya aplica timeout HTTP en HttpOptions. Evitamos envolverlo
                    # en ThreadPoolExecutor: su context manager esperaba al hilo incluso
                    # después del timeout del Future y podía bloquear el supervisor.
                    texto = _llamar_sync(api_key, modelo, prompt, schema_cls)

                    etiqueta = f"{modelo} (Key #{idx_real}/{len(keys)})"
                    with _LOCK_POOL:
                        _CACHE_RESPUESTAS[hash_prompt] = (time.monotonic() + ttl_cache_seg, texto, etiqueta)
                    return texto, etiqueta

                except TimeoutError as err:
                    ultimo_error = TimeoutError(f"Timeout HTTP en {modelo}: {str(err)[:160]}")
                    if log_fn:
                        log_fn(f"[GEMINI POOL] Timeout en {modelo}; se probará el siguiente modelo.")
                    break
                except (errors.ClientError, errors.ServerError, Exception) as err:
                    ultimo_error = err
                    msg_err = str(err)
                    if "429" in msg_err or "RESOURCE_EXHAUSTED" in msg_err:
                        with _LOCK_POOL:
                            _COOLDOWN_KEYS[api_key] = time.monotonic() + 65.0
                        break
                    if "503" in msg_err or "UNAVAILABLE" in msg_err:
                        if r_idx + 1 < reintentos_503:
                            time.sleep(2.5)
                            continue
                        if len(keys_ordenadas) > 1:
                            with _LOCK_POOL:
                                _COOLDOWN_KEYS[api_key] = time.monotonic() + 20.0
                        break
                    time.sleep(1.0)
                    break

    raise RuntimeError(f"Todas las keys/modelos fallaron ({len(keys)} keys activas): {ultimo_error}")