FROM python:3.13-slim
RUN pip install --no-cache-dir "mcp[cli]" requests
WORKDIR /app
COPY sms_modem_mcp.py .
EXPOSE 8000
CMD ["python", "sms_modem_mcp.py"]
