"""Bloqueo temporal por intentos fallidos de acceso, calculado a partir de la tabla `intentos_login`.

No hay contadores aparte: la tabla (de solo insercion para la app) es la fuente de verdad, asi que el bloqueo
sobrevive a reinicios, funciona con varios workers y deja rastro para auditar.

Reglas (umbrales en politica.py):
  * Cuenta: cuentan los fallos de contrasena y de codigo 2FA desde el ultimo acceso correcto (o desbloqueo del admin),
    con tope de 24 h. Cada escalon alcanzado bloquea desde el ultimo fallo; si al terminar se vuelve a fallar, el
    contador ya va alto y el bloqueo es igual o mayor.
  * IP: demasiados fallos desde una misma IP en 15 min bloquean esa IP, aunque cada intento use otro usuario.
  * Los intentos hechos DURANTE un bloqueo no cuentan ni lo alargan (no se puede castigar a un usuario legitimo
    insistiendo en su nombre), pero se registran.
  * El usuario inexistente se trata igual que el real: el mensaje y el bloqueo no revelan que cuentas existen.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from db import connection as c

from . import politica

# motivo_fallo de intentos_login. Solo los dos primeros cuentan para bloquear.
MOTIVO_CREDENCIALES = "credenciales invalidas"
MOTIVO_CODIGO = "codigo 2fa invalido"
MOTIVO_PENDIENTE_2FA = "pendiente 2fa"
MOTIVO_SUSPENDIDA = "cuenta suspendida"
MOTIVO_BLOQUEADO = "bloqueado"
MOTIVO_DESBLOQUEO = "desbloqueo administrativo"
MOTIVOS_QUE_CUENTAN = (MOTIVO_CREDENCIALES, MOTIVO_CODIGO)


@dataclass(frozen=True)
class Estado:
    fallos: int
    bloqueado_hasta: datetime | None
    segundos: int            # espera restante (0 si no esta bloqueado)

    @property
    def bloqueado(self) -> bool:
        return self.segundos > 0

    @property
    def intentos_restantes(self) -> int:
        """Fallos que faltan para el primer bloqueo (0 si ya hay uno vigente o se supero el primer umbral)."""
        return max(0, politica.ESCALONES_BLOQUEO[0][0] - self.fallos)


def normalizar(usuario: str | None) -> str:
    """Forma en que se cuenta un usuario: sin espacios, en minusculas y del largo de la columna."""
    return (usuario or "").strip().lower()[:50]


def _minutos_para(fallos: int) -> int:
    minutos = 0
    for umbral, duracion in politica.ESCALONES_BLOQUEO:
        if fallos >= umbral:
            minutos = duracion
    return minutos


def _estado(fallos: int, ultimo: datetime | None, minutos: int) -> Estado:
    if not fallos or ultimo is None or minutos == 0:
        return Estado(fallos, None, 0)
    hasta = ultimo + timedelta(minutes=minutos)
    segundos = int((hasta - datetime.now(timezone.utc)).total_seconds() + 0.999)
    return Estado(fallos, hasta if segundos > 0 else None, max(0, segundos))


def estado_cuenta(usuario: str) -> Estado:
    """Fallos vigentes y bloqueo de un usuario (exista o no)."""
    fila = c.fetch_one(
        "WITH corte AS (SELECT COALESCE(max(fecha_hora), '-infinity'::timestamptz) AS t FROM intentos_login "
        "               WHERE lower(usuario_escrito) = %(u)s AND (exitoso OR motivo_fallo = %(reset)s)) "
        "SELECT count(*) AS fallos, max(i.fecha_hora) AS ultimo FROM intentos_login i, corte "
        " WHERE lower(i.usuario_escrito) = %(u)s AND NOT i.exitoso AND i.motivo_fallo = ANY(%(motivos)s) "
        "   AND i.fecha_hora > corte.t AND i.fecha_hora > now() - make_interval(hours => %(horas)s)"
        # Las cuentas demo tienen la contrasena publica y no pueden cambiar nada: bloquearlas solo serviria para que
        # cualquiera las dejara sin servicio. Siguen sujetas al bloqueo por IP.
        "   AND NOT EXISTS (SELECT 1 FROM usuarios d WHERE lower(d.usuario) = %(u)s AND d.espejo_de IS NOT NULL)",
        {"u": normalizar(usuario), "reset": MOTIVO_DESBLOQUEO, "motivos": list(MOTIVOS_QUE_CUENTAN),
         "horas": politica.VENTANA_FALLOS_HORAS})
    return _estado(fila["fallos"], fila["ultimo"], _minutos_para(fila["fallos"]))


def estado_ip(ip: str) -> Estado:
    fila = c.fetch_one(
        "SELECT count(*) AS fallos, max(fecha_hora) AS ultimo FROM intentos_login "
        " WHERE ip = %s AND NOT exitoso AND motivo_fallo = ANY(%s) AND fecha_hora > now() - make_interval(mins => %s)",
        ((ip or "0.0.0.0")[:45], list(MOTIVOS_QUE_CUENTAN), politica.IP_VENTANA_MINUTOS))
    minutos = politica.IP_VENTANA_MINUTOS if fila["fallos"] >= politica.IP_MAX_FALLOS else 0
    return _estado(fila["fallos"], fila["ultimo"], minutos)


def estado(usuario: str, ip: str) -> Estado:
    """El bloqueo mas largo entre el de la cuenta y el de la IP."""
    cuenta, por_ip = estado_cuenta(usuario), estado_ip(ip)
    return cuenta if cuenta.segundos >= por_ip.segundos else por_ip


def registrar(usuario_escrito: str, usuario_id: int | None, exitoso: bool, ip: str, motivo: str | None = None) -> None:
    c.execute(
        "INSERT INTO intentos_login (usuario_escrito, usuario_id, exitoso, ip, motivo_fallo) VALUES (%s, %s, %s, %s, %s)",
        (normalizar(usuario_escrito) or None, usuario_id, exitoso, (ip or "0.0.0.0")[:45], motivo))


def desbloquear(usuario: str, usuario_id: int | None, ip: str) -> None:
    """Reinicia el contador de la cuenta (solo inserta: la tabla no se edita ni se borra)."""
    registrar(usuario, usuario_id, False, ip, MOTIVO_DESBLOQUEO)


def mensaje_bloqueo(segundos: int) -> str:
    minutos = max(1, -(-segundos // 60))
    if minutos >= 120:
        espera = f"{-(-minutos // 60)} horas"
    elif minutos >= 60:
        espera = "1 hora"
    else:
        espera = f"{minutos} minuto{'s' if minutos != 1 else ''}"
    return f"Demasiados intentos fallidos. Por seguridad, intenta de nuevo en {espera}."
