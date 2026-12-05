connect:
	ssh -i "$(HOME)/.ssh/id_ed25519" ubuntu@158.179.204.205

redeploy:
	docker rm -f botminton && \
	docker build -t botminton . && \
	docker run -d \
	  --name botminton \
	  --restart unless-stopped \
	  --env-file .env \
	  -p 127.0.0.1:8000:8000 \
	  botminton
