from gateway.server import app
from dashboard.server import app as dashboard_app

app.mount("/", dashboard_app)
