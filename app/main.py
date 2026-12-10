from fastapi import FastAPI

app = FastAPI(title="x-trade-executor")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
