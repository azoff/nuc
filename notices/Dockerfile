FROM python:3.12-alpine
COPY notices.py /app/notices.py
ENV PYTHONUNBUFFERED=1
# root only to read Docker's container files, which are mounted read-only
HEALTHCHECK --interval=1m --start-period=1m CMD python -c "import sys,time,os; sys.exit(time.time()-os.path.getmtime('/state/heartbeat') > 120)"
CMD ["python", "-I", "/app/notices.py"]
