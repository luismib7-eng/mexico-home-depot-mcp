FROM apify/actor-python:3.12

COPY requirements.txt ./
RUN echo "Python version:" && python --version \
 && pip install --no-cache-dir -r requirements.txt \
 && pip freeze

COPY . ./
RUN python3 -m compileall -q src/

# Refuse FastMCP's long-lived `subscriptions/listen` stream: an open stream can keep
# a Standby run alive (and billing) after the MCP client is gone.
ENV FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN=false

CMD ["python3", "-m", "src"]
