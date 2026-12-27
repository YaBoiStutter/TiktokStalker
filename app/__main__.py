import uvicorn

from . import config, logbuf

if __name__ == "__main__":
    logbuf.setup_logging()
    uvicorn.run("app.main:app", host="0.0.0.0", port=config.PORT, log_config=None,
                proxy_headers=True, forwarded_allow_ips="*",
                access_log=False, ws="none", lifespan="on",
                # Someone watching a live is a request that never ends: don't let it hold up a shutdown,
                # or Docker would kill the app before recordings are saved.
                timeout_graceful_shutdown=2)
