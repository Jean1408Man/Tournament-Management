# Contrato HTTP v1

[openapi-v1.json](openapi-v1.json) es el contrato de máquina de la API pública,
versión 1.2.0. La aplicación publica el mismo documento en
`/api/v1/openapi.json`. Qué hace cada ruta y qué promete cada respuesta:
[doc/api-contract.md](../doc/api-contract.md).

Regenerarlo desde la aplicación (no requiere servidor ni base):

```bash
uv run python contracts/export-openapi.py
```

Comprobar que la aplicación y el archivo coinciden, y que ninguna ruta interna
aparece en él:

```bash
uv run pytest tests/unit/test_api_contract.py -q
```
