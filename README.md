# LedgerMind
Automatical accounting by AI agent

Step 1 — Start PostgreSQL once (only needed after reboot):
# After logging out/in (docker group applied):
docker compose up -d postgres

# Until then, use:
newgrp docker -c "docker compose up -d postgres"

Step 2 — Run the backend:
cd backend
uv run uvicorn app.main:app --reload
# → http://127.0.0.1:8000
# → http://127.0.0.1:8000/docs  (Swagger UI)

Step 3 — Run the frontend:
cd frontend
uv run streamlit run app.py
# → http://127.0.0.1:8501

Tests (no DB needed):
cd backend
uv run pytest -v

# signal
http://10.6.88.239:8080/v1/qrcodelink?device_name=LedgerMind