FROM apache/airflow:2.10.5

USER airflow

# Базовый образ 2.10.5 содержит pyarrow==19.0.0 (баг Parquet #45283) и numpy==1.26.4.
# pyarrow>=26 требует NumPy 2.0+, поэтому фиксируем совместимую ветку <26 (25.0.1).
RUN pip install --no-cache-dir --upgrade "pyarrow>=20.0.0,<26.0.0" \
    && python -m venv /home/airflow/dbt-venv \
    && /home/airflow/dbt-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /home/airflow/dbt-venv/bin/pip install --no-cache-dir "dbt-postgres>=1.10.5,<1.12"