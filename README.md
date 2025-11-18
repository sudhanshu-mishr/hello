# 108 store (Flask)

Simple Flask e-commerce demo for ordering eyewear.

Quick start (Windows PowerShell):

```powershell
# Create venv (if you haven't already)
python -m venv env
.\env\Scripts\Activate.ps1
pip install -r requirements.txt

# Initialize database with sample products
python data\init_db.py

# Run app
python app.py
```

Open http://127.0.0.1:5000 in your browser. Admin panel is at /admin (no auth in this demo).
