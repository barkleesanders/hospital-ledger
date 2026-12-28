"""Run a script with every outbound connection recorded and refused."""
import runpy, socket, sys


def refuse(*a, **k):
    print("CONNECTION-ATTEMPTED", a[:2], file=sys.stderr, flush=True)
    raise OSError("probe: no network")


socket.socket.connect = socket.socket.connect_ex = refuse
socket.getaddrinfo = socket.create_connection = refuse
script = sys.argv[1]
sys.argv = [script]
sys.path.insert(0, script.rsplit("/", 1)[0])
runpy.run_path(script, run_name="__main__")
