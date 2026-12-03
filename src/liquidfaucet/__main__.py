import uvicorn

from liquidfaucet import config

if __name__ == "__main__":
    uvicorn.run(
        "liquidfaucet.web:build",
        factory=True,
        host="0.0.0.0",  # noqa: S104 - binds inside its container; publish the port on a private address only
        port=config.port(),
        server_header=False,
        access_log=False,
        timeout_keep_alive=config.KEEP_ALIVE_SECONDS,
    )
