FROM python:3.12-alpine
WORKDIR /app
COPY site/ /app/site/
CMD python -m http.server "${PORT:-8080}" --bind 0.0.0.0 --directory /app/site
