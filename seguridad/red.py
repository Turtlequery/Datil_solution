"""IP real de quien visita la app cuando llega por el tunel de Cloudflare.

En la Raspberry el tunel (cloudflared) corre en el anfitrion y entra al contenedor por la red de Docker: sin esto
todas las visitas parecen venir de 172.19.0.1 y el bloqueo por IP termina siendo uno solo para todo el mundo.

Cloudflare manda la IP de la persona en `CF-Connecting-IP`. Esa cabecera solo se cree si la conexion directa viene de
un proxy de confianza (DATIL_PROXIES_CONFIABLES, lista de redes CIDR separadas por comas); desde cualquier otro lado se
ignora, porque el cliente la puede escribir a mano para esquivar el bloqueo. Sin la variable no se cree en ningun caso.
"""
import ipaddress
import os


def _redes(texto: str):
    redes = []
    for parte in (texto or "").split(","):
        parte = parte.strip()
        if parte:
            redes.append(ipaddress.ip_network(parte, strict=False))
    return tuple(redes)


def _ip(texto):
    try:
        return ipaddress.ip_address((texto or "").strip())
    except ValueError:
        return None


class ProxyConfiable:
    """Middleware WSGI: cambia REMOTE_ADDR por la IP de CF-Connecting-IP cuando la conexion viene del tunel."""

    def __init__(self, app, confiables: str | None = None):
        self.app = app
        self.redes = _redes(os.environ.get("DATIL_PROXIES_CONFIABLES", "") if confiables is None else confiables)

    def __call__(self, environ, start_response):
        directa = _ip(environ.get("REMOTE_ADDR"))
        if self.redes and directa is not None and any(directa in red for red in self.redes):
            real = _ip(environ.get("HTTP_CF_CONNECTING_IP"))
            if real is not None:
                environ["datil.ip_del_proxy"] = environ.get("REMOTE_ADDR")
                environ["REMOTE_ADDR"] = str(real)
        return self.app(environ, start_response)
