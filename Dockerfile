FROM python:3.15-slim
# mcp 2.x renamed FastMCP -> MCPServer; the server code is v1 API, so pin <2
RUN pip install --no-cache-dir "mcp[cli]<2" requests
WORKDIR /app
COPY sms_modem_mcp.py .
EXPOSE 8000
CMD ["python", "sms_modem_mcp.py"]
