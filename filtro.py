# -*- coding: utf-8 -*-
"""
filtro.py - Servidor DNS local de filtrado de contenido.

Funcionamiento:
  - Escucha consultas DNS en 127.0.0.1:53 (tu PC apunta su DNS aqui).
  - Para cada dominio consultado decide:
        * BLOQUEAR  -> responde 0.0.0.0 (la conexion no se puede hacer).
        * PERMITIR  -> reenvia la consulta al DNS de internet (upstream).
  - Se bloquea si:
        * el dominio (o un dominio padre) esta en alguna lista de dominios,
        * el dominio CONTIENE alguna palabra clave que tu definas,
        * la IP que devuelve el upstream esta en tu lista de IPs bloqueadas.

No usa SafeSearch de Google ni descifra trafico: bloquea destinos por DNS.
"""

import json
import os
import socket
import socketserver
import threading
import time
from datetime import datetime

try:
    from dnslib import DNSRecord, RR, A, AAAA, QTYPE, RCODE
except ImportError:
    raise SystemExit(
        "Falta la libreria 'dnslib'. Instalala con:\n"
        "    python -m pip install -r requirements.txt"
    )

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
LISTAS_DIR = os.path.join(BASE, "listas")
LOG_PATH = os.path.join(BASE, "logs", "bloqueados.log")


# --------------------------------------------------------------------------
# Carga de configuracion y listas
# --------------------------------------------------------------------------
def cargar_config():
    # utf-8-sig tolera un BOM al inicio (si algun editor/PowerShell lo agrego) sin
    # romperse. Antes, un BOM en config.json hacia crashear el filtro al arrancar
    # (proceso muerto -> sin DNS -> sin internet tras cada reinicio).
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def _parsear_linea_dominio(linea):
    """Acepta formato 'hosts' (0.0.0.0 dominio) o solo el dominio."""
    linea = linea.strip()
    if not linea or linea.startswith("#"):
        return None
    partes = linea.split()
    # formato hosts: "0.0.0.0 ejemplo.com"  o  "127.0.0.1 ejemplo.com"
    if len(partes) >= 2 and (partes[0] in ("0.0.0.0", "127.0.0.1", "::1")):
        dom = partes[1]
    else:
        dom = partes[0]
    dom = dom.lower().strip(".")
    if dom in ("localhost", "localhost.localdomain", "broadcasthost"):
        return None
    return dom or None


def cargar_listas():
    """Devuelve (set_dominios, lista_palabras, set_ips)."""
    dominios = set()
    palabras = []
    ips = set()

    # Todos los .txt dentro de /listas se tratan como listas de DOMINIOS,
    # excepto los archivos especiales de palabras e IPs.
    especiales = {"palabras_clave.txt", "ips_bloqueadas.txt"}

    for nombre in os.listdir(LISTAS_DIR):
        if not nombre.lower().endswith(".txt"):
            continue
        ruta = os.path.join(LISTAS_DIR, nombre)

        if nombre == "palabras_clave.txt":
            with open(ruta, "r", encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    ln = ln.strip().lower()
                    if ln and not ln.startswith("#"):
                        palabras.append(ln)
            continue

        if nombre == "ips_bloqueadas.txt":
            with open(ruta, "r", encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    ln = ln.strip()
                    if ln and not ln.startswith("#"):
                        ips.add(ln)
            continue

        if nombre in especiales:
            continue

        with open(ruta, "r", encoding="utf-8", errors="ignore") as f:
            for ln in f:
                dom = _parsear_linea_dominio(ln)
                if dom:
                    dominios.add(dom)

    return dominios, palabras, ips


# --------------------------------------------------------------------------
# Logica de decision
# --------------------------------------------------------------------------
class Filtro:
    def __init__(self, config):
        self.config = config
        self.dominios, self.palabras, self.ips = cargar_listas()
        self.lock = threading.Lock()
        print(f"[OK] Listas cargadas: {len(self.dominios)} dominios, "
              f"{len(self.palabras)} palabras clave, {len(self.ips)} IPs.")

    def recargar(self):
        with self.lock:
            self.dominios, self.palabras, self.ips = cargar_listas()
        print(f"[OK] Listas RECARGADAS: {len(self.dominios)} dominios, "
              f"{len(self.palabras)} palabras, {len(self.ips)} IPs.")

    def dominio_bloqueado(self, qname):
        qname = qname.lower().strip(".")
        with self.lock:
            # 1) coincidencia exacta o de dominio padre
            labels = qname.split(".")
            for i in range(len(labels) - 1):
                if ".".join(labels[i:]) in self.dominios:
                    return "lista"
            if qname in self.dominios:
                return "lista"
            # 2) palabra clave dentro del dominio
            for palabra in self.palabras:
                if palabra in qname:
                    return f"palabra '{palabra}'"
        return None

    def ip_bloqueada(self, ip):
        with self.lock:
            return ip in self.ips


# --------------------------------------------------------------------------
# Servidor DNS
# --------------------------------------------------------------------------
def registrar_bloqueo(dominio, motivo):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  BLOQUEADO  {dominio}  ({motivo})\n")
    except Exception:
        pass


# DNS de respaldo que se suman a upstream/upstream2 si config.json no define
# "upstreams_extra". Solo resuelven lo YA PERMITIDO: la decision de bloquear
# se toma antes de reenviar, asi que no cambian nada del filtrado.
UPSTREAMS_RESPALDO = ["8.8.8.8", "8.8.4.4"]

# rcode que no sirven como respuesta definitiva (SERVFAIL, REFUSED): se guardan
# solo por si ningun otro upstream contesta algo mejor.
_RCODES_MALOS = (2, 5)


def reenviar_upstream(data, upstreams, puerto, timeout_total=2.5, reenvio_cada=0.8):
    """Pregunta a TODOS los upstream a la vez y devuelve la primera respuesta util.

    Antes se probaban en orden con 3 s x 2 intentos por servidor: si 1.1.1.1
    perdia paquetes, una consulta podia tardar hasta 12 s. Windows no espera
    tanto, su prueba de internet (NCSI) fallaba y la "recuperacion automatica"
    de WLAN reiniciaba el adaptador Wi-Fi (se desaparecia ~10-20 s).
    Ahora: envio en paralelo, reenvio cada `reenvio_cada` s y limite total
    `timeout_total` s (por debajo de lo que espera el cliente DNS de Windows)."""
    if len(data) < 12:
        raise ValueError("consulta DNS invalida")
    qid = data[:2]
    validos = set(upstreams)
    destinos = [(ip, puerto) for ip in upstreams]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        inicio = time.monotonic()
        limite = inicio + timeout_total
        proximo_envio = inicio
        respuesta_mala = None
        while True:
            ahora = time.monotonic()
            if ahora >= limite:
                break
            if ahora >= proximo_envio:
                for d in destinos:
                    try:
                        s.sendto(data, d)
                    except OSError:
                        pass
                proximo_envio = ahora + reenvio_cada
            s.settimeout(max(0.01, min(proximo_envio, limite) - ahora))
            try:
                resp, origen = s.recvfrom(4096)
            except OSError:
                # timeout de espera, o WSAECONNRESET por ICMP de un upstream
                continue
            if origen[0] not in validos or len(resp) < 12 or resp[:2] != qid:
                continue
            if (resp[3] & 0x0F) in _RCODES_MALOS:
                respuesta_mala = respuesta_mala or resp
                continue
            return resp
        if respuesta_mala is not None:
            return respuesta_mala
        raise TimeoutError("upstream sin respuesta")
    finally:
        s.close()


class CacheDNS:
    """Cache de respuestas de dominios PERMITIDOS (los bloqueados nunca llegan aqui).

    - Respeta el TTL (acotado entre ttl_min y ttl_max).
    - Si internet falla un momento, devuelve la ultima respuesta conocida
      ("serve-stale", RFC 8767) con TTL corto, en vez de dejar al PC sin DNS.
      Eso evita que Windows crea que no hay internet y reinicie el Wi-Fi."""

    def __init__(self, max_entradas=5000, ttl_min=5, ttl_max=300,
                 ttl_negativo=30, max_rancio=3600, ttl_rancio=30):
        self.max_entradas = max_entradas
        self.ttl_min = ttl_min
        self.ttl_max = ttl_max
        self.ttl_negativo = ttl_negativo
        self.max_rancio = max_rancio
        self.ttl_rancio = ttl_rancio
        self.datos = {}
        self.lock = threading.Lock()

    @staticmethod
    def clave(request):
        q = request.q
        return (str(q.qname).lower().rstrip("."), q.qtype, q.qclass)

    def guardar(self, clave, respuesta):
        try:
            parsed = DNSRecord.parse(respuesta)
        except Exception:
            return
        if parsed.header.tc:
            return
        rcode = parsed.header.rcode
        if rcode == RCODE.NOERROR and parsed.rr:
            ttl = min(rr.ttl for rr in parsed.rr)
            ttl = max(self.ttl_min, min(self.ttl_max, ttl))
        elif rcode in (RCODE.NOERROR, RCODE.NXDOMAIN):
            ttl = self.ttl_negativo
        else:
            return
        ahora = time.monotonic()
        with self.lock:
            if len(self.datos) >= self.max_entradas:
                self._purgar(ahora)
            self.datos[clave] = (respuesta, ahora, ahora + ttl)

    def _purgar(self, ahora):
        viejas = [k for k, (_, _, exp) in self.datos.items()
                  if ahora - exp > self.max_rancio]
        for k in viejas:
            del self.datos[k]
        if len(self.datos) >= self.max_entradas:
            por_edad = sorted(self.datos.items(), key=lambda kv: kv[1][1])
            for k, _ in por_edad[: len(por_edad) // 2]:
                del self.datos[k]

    def buscar(self, clave, request_id, permitir_rancio=False):
        ahora = time.monotonic()
        with self.lock:
            entrada = self.datos.get(clave)
        if entrada is None:
            return None
        respuesta, _, expira = entrada
        restante = expira - ahora
        if restante > 0:
            ttl_salida = max(1, int(restante))
        elif permitir_rancio and -restante <= self.max_rancio:
            ttl_salida = self.ttl_rancio
        else:
            return None
        try:
            parsed = DNSRecord.parse(respuesta)
            parsed.header.id = request_id
            for rr in parsed.rr + parsed.auth:
                rr.ttl = min(rr.ttl, ttl_salida)
            return parsed.pack()
        except Exception:
            return None


def construir_respuesta_bloqueo(request, block_ip):
    reply = request.reply()
    qtype = QTYPE[request.q.qtype]
    if qtype == "A":
        reply.add_answer(RR(request.q.qname, QTYPE.A, rdata=A(block_ip), ttl=60))
    elif qtype == "AAAA":
        reply.add_answer(RR(request.q.qname, QTYPE.AAAA, rdata=AAAA("::"), ttl=60))
    else:
        reply.header.rcode = RCODE.NXDOMAIN
    return reply.pack()


def hacer_handler(filtro):
    cfg = filtro.config
    upstreams = [cfg["upstream"]]
    if cfg.get("upstream2"):
        upstreams.append(cfg["upstream2"])
    for ip in cfg.get("upstreams_extra", UPSTREAMS_RESPALDO):
        if ip and ip not in upstreams:
            upstreams.append(ip)
    upstream_port = cfg.get("upstream_port", 53)
    cache = CacheDNS()
    block_ip = cfg.get("block_response", "0.0.0.0")
    log_blocked = cfg.get("log_blocked", True)

    class DNSHandler(socketserver.BaseRequestHandler):
        def handle(self):
            data, sock = self.request
            try:
                request = DNSRecord.parse(data)
            except Exception:
                return
            qname = str(request.q.qname).rstrip(".")

            motivo = filtro.dominio_bloqueado(qname)
            if motivo:
                if log_blocked:
                    registrar_bloqueo(qname, motivo)
                sock.sendto(construir_respuesta_bloqueo(request, block_ip),
                            self.client_address)
                return

            # Permitido: primero la cache, si no, el DNS de internet
            clave = CacheDNS.clave(request)
            respuesta = cache.buscar(clave, request.header.id)
            if respuesta is None:
                try:
                    respuesta = reenviar_upstream(data, upstreams, upstream_port)
                except Exception:
                    respuesta = None
                if respuesta is not None and (respuesta[3] & 0x0F) not in _RCODES_MALOS:
                    cache.guardar(clave, respuesta)
                else:
                    # internet fallo: ultima respuesta conocida, si la hay
                    rancia = cache.buscar(clave, request.header.id, permitir_rancio=True)
                    if rancia is not None:
                        respuesta = rancia
                if respuesta is None:
                    # sin upstream ni cache: SERVFAIL vacio
                    reply = request.reply()
                    reply.header.rcode = RCODE.SERVFAIL
                    sock.sendto(reply.pack(), self.client_address)
                    return

            # Bloqueo por IP de respuesta (si configuraste IPs)
            if filtro.ips:
                try:
                    parsed = DNSRecord.parse(respuesta)
                    for rr in parsed.rr:
                        if QTYPE[rr.rtype] in ("A", "AAAA"):
                            if filtro.ip_bloqueada(str(rr.rdata)):
                                if log_blocked:
                                    registrar_bloqueo(qname, f"IP {rr.rdata}")
                                sock.sendto(
                                    construir_respuesta_bloqueo(request, block_ip),
                                    self.client_address)
                                return
                except Exception:
                    pass

            sock.sendto(respuesta, self.client_address)

    return DNSHandler


class ServidorUDP(socketserver.ThreadingUDPServer):
    # False: evita que dos instancias compartan el puerto 53 en silencio
    # (en Windows SO_REUSEADDR en UDP reparte paquetes de forma impredecible).
    allow_reuse_address = False
    daemon_threads = True


def main():
    config = cargar_config()
    filtro = Filtro(config)

    addr = (config.get("listen_addr", "127.0.0.1"),
            config.get("listen_port", 53))
    servidor = ServidorUDP(addr, hacer_handler(filtro))

    print(f"[OK] Filtro DNS escuchando en {addr[0]}:{addr[1]} "
          f"(upstream {config['upstream']}).")
    print("     Para detener: Ctrl+C  (o usa desinstalar.ps1 con contrasena).")

    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\n[..] Detenido por el usuario.")
        servidor.shutdown()


if __name__ == "__main__":
    main()
