service:=nuc

all: permissions mount install build daemon enable start

permissions:
	sudo usermod -aG docker $(USER) # requires logout/login

mount:
	sudo mount -av

install:
	sudo apt update
	sudo apt remove -y docker docker.io containerd runc
	sudo apt install -y apt-transport-https ca-certificates curl gnupg lsb-release
	curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg
	echo \
	  "deb [arch=amd64 signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] https://download.docker.com/linux/ubuntu \
	  $(shell lsb_release -cs) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
	sudo apt update
	sudo apt install -y docker-ce docker-ce-cli containerd.io

build:
	docker compose build

daemon:
	sudo cp -fv system/nuc.service /etc/systemd/system/$(service).service

enable:
	sudo systemctl enable $(service)

start:
	sudo systemctl start $(service)

status:
	sudo systemctl status $(service)

journal:
	sudo journalctl -fu $(service)

logs:
	docker compose logs -f

hooks:
	cp -vf .githooks/* .git/hooks/
	git config --local receive.denyCurrentBranch updateInstead

sync:
	docker compose --compatibility up -d --build --force-recreate --remove-orphans

origin:
	git remote rm origin || true
	git remote add origin git@github.com:azoff/nuc.git
	git remote set-url --add origin "$$(grep ^DEPLOY_REMOTE= .env | cut -d= -f2-)"

deploy-key:
	[ -f ~/.ssh/id_ed25519.pub ] || ssh-keygen -t ed25519 -C "nuc" -f ~/.ssh/id_ed25519
	cat ~/.ssh/id_ed25519.pub
	ssh git@github.com

# SSH: keys only, one account, few guesses per connection (system/sshd-hardening.conf)
# The file sorts before Ubuntu's 50-cloud-init.conf, and sshd keeps the first value it reads.
ssh-hardening:
	sudo install -m 644 system/sshd-hardening.conf /etc/ssh/sshd_config.d/10-nuc-hardening.conf
	sudo sshd -t || { sudo rm -f /etc/ssh/sshd_config.d/10-nuc-hardening.conf; exit 1; }
	sudo systemctl reload ssh
	sudo sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|allowusers|maxauthtries|logingracetime|maxstartups) '

# host firewall that enforces crowdsec's bans: https://docs.crowdsec.net/u/bouncers/firewall
crowdsec-host:
	[ -f crowdsec/firewall-bouncer.yaml ] || cp crowdsec/firewall-bouncer.yaml.example crowdsec/firewall-bouncer.yaml
	curl -s https://install.crowdsec.net | sudo sh
	sudo apt install -y crowdsec-firewall-bouncer-nftables
	sudo ln -sfv $(CURDIR)/crowdsec/firewall-bouncer.yaml /etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml
	sudo mkdir -p /etc/systemd/system/crowdsec-firewall-bouncer.service.d
	printf '[Service]\nEnvironmentFile=$(CURDIR)/.env\n' | sudo tee /etc/systemd/system/crowdsec-firewall-bouncer.service.d/env.conf
	sudo systemctl daemon-reload
	sudo systemctl restart crowdsec-firewall-bouncer
	sudo systemctl --no-pager status crowdsec-firewall-bouncer

# formats the WD Passport and moves the photo data off the root disk; follow with: journalctl -fu passport
passport:
	sudo systemd-run --unit=passport --collect --setenv=FORCE=$(FORCE) $(CURDIR)/system/passport.sh

# signs reminders-sync in to Google Tasks: paste the OAuth client ID and secret, approve, then paste the address the browser lands on
tasks-login:
	umask 077 && docker compose run --rm -T reminders-sync tasks-login > .env.tasks
	sed -i '/^GOOGLE_TASKS_\(CLIENT_ID\|CLIENT_SECRET\|REFRESH_TOKEN\)=/d' .env && sed -i -e '$$a\' .env && cat .env.tasks >> .env && rm -f .env.tasks
	docker compose --compatibility up -d --no-deps reminders-sync
