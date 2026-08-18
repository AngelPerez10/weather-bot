FROM python:3.12-slim AS runtime

RUN addgroup --system app && adduser --system --ingroup app app
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && chown -R app:app /app
USER app
EXPOSE 8080
CMD ["uvicorn", "weather_trader.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
