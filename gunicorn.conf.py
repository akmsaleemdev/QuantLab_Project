"""One monitoring coordinator per persistent disk."""
import os

bind = "0.0.0.0:" + os.environ.get("PORT", "10000")
workers = 1
threads = 4
timeout = 60
graceful_timeout = 30
accesslog = "-"
errorlog = "-"


def post_worker_init(worker):
    from web_app import start_monitor
    start_monitor()


def worker_exit(server, worker):
    from web_app import shutdown
    shutdown()
