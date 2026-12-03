"""Conexión a Postgres para los scripts RPA que hablan con Control Vehicular.

Extraído de `jobs_programados/fleetup_viajes.py`: ese módulo ya resolvía las
credenciales de la base desde el mismo secreto de Secret Manager que usa el
backend NestJS (`SECRETO_CONTROL_VEHICULAR`), pero la conexión vivía inline
dentro de `refrescar_dispositivos()`. Los scripts de Supramax
(`jobs_programados/supramax_saldos_rpa.py`, `jobs_por_evento/supramax_dispersion_rpa.py`)
necesitan la misma conexión sin duplicar la lectura del secreto, así que se
saca aquí para que ambos (y cualquier extractor futuro) la compartan.

Nunca se cachea el secreto a nivel de módulo: cada llamada a
`cargar_secretos()` vuelve a pedirlo a Secret Manager. Son procesos cortos de
cron/polling, no un servidor de larga vida -- el costo de una llamada extra
por corrida es insignificante comparado con el riesgo de quedarse en memoria
con una contraseña que ya rotó.
"""

import json
import os

import psycopg2
from google.cloud import secretmanager

# Mismo default que usa `jobs_programados/fleetup_viajes.py`: si algún día se corre
# desde Cloud Run con otro proyecto, esto se sobreescribe por variable de
# entorno sin tocar código.
SECRETO_CONTROL_VEHICULAR = os.getenv(
    "SECRETO_CONTROL_VEHICULAR",
    "projects/herramientas-desarrollo/secrets/"
    "control-vehicular-localhost-secrets/versions/latest",
)


LLAVES_BASE = ("DB_HOST", "DB_PORT", "DB_USERNAME", "DB_PASSWORD", "DB_DATABASE")


def secretos_del_entorno() -> dict | None:
    """La configuración que ya trae el entorno, cuando el backend no usa
    Secret Manager.

    En el clúster el backend corre con `SKIP_SECRETS=true`: DevOps le inyecta
    las llaves como variables de entorno y nunca lee el secreto. Los robots
    que lanza `JobsService` heredan ese entorno completo, así que lo que
    necesitan ya está ahí. Pedir el secreto por su cuenta los mandaba al de
    localhost de desarrollo, que la cuenta del pod no puede leer: 403 a los
    17 s, sin tomar el pedido (2026-11-10).

    Basta con que el entorno traiga la conexión a la base: así no depende de
    cómo se llame la bandera en el despliegue. En la Mac (launchd) esas
    variables no existen y se sigue leyendo el secreto.
    """
    if os.getenv("SKIP_SECRETS") == "true" or all(
        os.getenv(llave) for llave in LLAVES_BASE
    ):
        return dict(os.environ)

    return None


def cargar_secretos() -> dict:
    """El secreto compartido con `control-vehicular`: credenciales de FleetUp,
    de la base, etc. Se filtra aquí solo lo que hace falta para conectar."""
    del_entorno = secretos_del_entorno()

    if del_entorno is not None:
        return del_entorno

    cliente = secretmanager.SecretManagerServiceClient()
    respuesta = cliente.access_secret_version(
        request={"name": SECRETO_CONTROL_VEHICULAR}
    )
    return json.loads(respuesta.payload.data.decode())


def conectar_postgres(cfg: dict | None = None):
    """Conexión `psycopg2` lista para usar, a la misma base que usa el backend.

    `cfg` es opcional para quien ya cargó el secreto por otro motivo (por
    ejemplo, para leer también `SUPRAMAX_URL` del mismo secreto) y no quiere
    pedirlo dos veces a Secret Manager.
    """
    cfg = cfg or cargar_secretos()
    return psycopg2.connect(
        host=cfg["DB_HOST"],
        port=int(cfg["DB_PORT"]),
        user=cfg["DB_USERNAME"],
        password=cfg["DB_PASSWORD"],
        dbname=cfg["DB_DATABASE"],
        # Sin esto, si la red se cae a media consulta el socket queda
        # "ESTABLISHED" para siempre y el proceso se cuelga esperando la
        # respuesta (pasó el 2026-11-05: la dispersión de Supramax quedó 8 h
        # trabada en un commit, y launchd no arranca otra corrida mientras la
        # anterior siga viva). Con keepalives la conexión muerta se detecta en
        # ~1 min y la corrida truena; la siguiente pasada vuelve a conectar.
        connect_timeout=15,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
    )
