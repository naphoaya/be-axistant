import multiprocessing
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
worker_class = "uvicorn.workers.UvicornWorker"
workers = int(os.environ.get("WEB_CONCURRENCY", multiprocessing.cpu_count() * 2 + 1))
# App Service closes requests after 230 seconds
timeout = 230
max_requests = 1000
max_requests_jitter = 50
accesslog = "-"
errorlog = "-"
