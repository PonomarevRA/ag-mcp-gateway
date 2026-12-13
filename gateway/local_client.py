"""Send local control and transport requests without inheriting system proxies."""

import httpx


def local_client(token: str | None, timeout: float) -> httpx.AsyncClient:
    """Use a direct connection so a local credential never passes through proxy settings."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.AsyncClient(headers=headers, timeout=timeout, trust_env=False, follow_redirects=False)


async def read_status(origin: str, profile: str, token: str | None, timeout: float) -> dict:
    """Fetch authenticated CLI status without printing connection details on failure."""
    async with local_client(token, timeout) as http:
        response = await http.get(f"{origin}/api/status/{profile}")
        response.raise_for_status()
        return response.json()
