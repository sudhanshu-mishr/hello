Deployment notes (Render)

This project can be deployed to Render as a Python web service.

Recommended environment variables (set in Render dashboard):
- FLASK_SECRET - Flask SECRET_KEY
- STRIPE_SECRET_KEY - Stripe secret key (optional)
- STRIPE_PUBLISHABLE_KEY - Stripe publishable key (optional)
- STRIPE_WEBHOOK_SECRET - Stripe webhook signing secret (optional)
- RAZORPAY_KEY_ID - Razorpay key id (optional)
- RAZORPAY_KEY_SECRET - Razorpay secret (optional)
- RAZORPAY_WEBHOOK_SECRET - Razorpay webhook secret (optional)
- SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, EMAIL_FROM - for email sending

Render setup:
1. Create a new Web Service (Python) on Render, connect your Git repo.
2. Set the Build Command: `pip install -r requirements.txt`
3. Set the Start Command: `gunicorn app:app --bind 0.0.0.0:$PORT --workers 2`
4. Set environment variables in the Render dashboard.
5. Deploy. Render will provide automatic HTTPS.

Local test with dotenv (optional):
- Create a `.env` file with the required variables and use `python-dotenv` to load them locally (already added to requirements).

Notes:
- Configure Stripe and Razorpay webhooks to point to `/webhook/stripe` and `/webhook/razorpay` respectively.
- For production-rate limiting use a Redis backend for Flask-Limiter.
