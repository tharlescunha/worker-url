# Roteiro: worker em container na máquina Linux real

Tudo abaixo foi exercitado no WSL (Ubuntu 24.04, Podman rootless) contra um backend local. O que **não** foi provado fora
da máquina real está na seção "Só se prova aqui". Nada neste roteiro mexe nas máquinas Windows.

Convenções: `BASE=/opt/orkaflow`, usuário de serviço `orka` (sem sudo, sem login interativo).

## 1. Preparar o servidor (uma vez, como root)

```bash
apt-get update && apt-get install -y podman git python3-venv uidmap
useradd -m -s /bin/bash orka
loginctl enable-linger orka                 # o serviço do orka sobrevive sem sessão aberta
grep orka /etc/subuid /etc/subgid           # tem de listar uma faixa (ex.: orka:100000:65536)
```

Limites de memória, CPU e processos **só valem com cgroup v2 delegado**. Sem isso o Podman ignora os limites em
silêncio. Confira como `orka`:

```bash
stat -fc %T /sys/fs/cgroup                  # tem de dizer cgroup2fs
cat /sys/fs/cgroup/user.slice/user-$(id -u orka).slice/user@$(id -u orka).service/cgroup.controllers
# tem de listar: cpu memory pids
```

Se faltar `memory` ou `pids`, crie `/etc/systemd/system/user@.service.d/delegate.conf` com
`[Service]` / `Delegate=cpu cpuset io memory pids` e rode `systemctl daemon-reload`. Depois reinicie a sessão do `orka`.

**Prova dos limites (faça antes de tudo):**

```bash
sudo -iu orka podman run --rm --memory=64m --pids-limit=20 docker.io/library/python:3.12-slim \
  python -c "import subprocess; [subprocess.Popen(['sleep','5']) for _ in range(200)]"
# tem de falhar com BlockingIOError (limite de processos aplicado)
```

## 2. Instalar o worker

Mesmo caminho das outras máquinas (`instalar_servico.sh`), com o modo container ligado por um *drop-in* (não editar a
unit original):

```bash
sudo ORKAFLOW_BASE_DIR=/opt/orkaflow ORKAFLOW_RUN_USER=orka ./linux/instalar_servico.sh
sudo systemctl edit orkaflow-worker      # cole o bloco abaixo
```

```ini
[Service]
Environment=ORKAFLOW_EXECUTOR=container
Environment=ORKAFLOW_CONTAINER_BUILD=1
# Segredos da task ficam em RAM (tmpfs). Padrão já é /dev/shm/orkaflow-run; só mude se precisar.
# Environment=ORKAFLOW_SECRET_DIR=/dev/shm/orkaflow-run
# Teto da pasta de saída de cada container (MB). Padrão 2048; 0 desliga.
# Environment=ORKAFLOW_OUT_MAX_MB=2048
```

Registre o runner como nas outras máquinas (token do painel). No painel, em **Configuração do runner**, o limite de
vagas em background desta máquina sobe até **20** (nas demais continua 5).

## 3. Imagem do robô

A imagem **base** é `docker.io/library/python:3.12-slim` (troque com `ORKAFLOW_CONTAINER_BASE_IMAGE` se o servidor não
alcançar o Docker Hub; nesse caso baixe antes: `sudo -iu orka podman pull <imagem>`). Com `ORKAFLOW_CONTAINER_BUILD=1` o
worker constrói **uma imagem por versão (commit) do robô** na primeira task e reaproveita nas seguintes. A versão
precisa ter commit fixo; `auto_update` não é aceito em container.

Robô que usa navegador precisa de uma base com ele (ex.: imagem do Playwright). **Quem escolhe é o próprio robô**,
sem mexer no servidor: na raiz do repositório dele, um `orka.container.json` (vale para o commit da versão):

```json
{"base_image": "mcr.microsoft.com/playwright/python:v1.57.0-noble", "python": "python3", "memory": "2g", "cpus": 1}
```

Todos os campos são opcionais; sem o arquivo vale o padrão acima (`ORKAFLOW_CONTAINER_BASE_IMAGE` ou o Python slim).
O worker baixa a base na primeira vez. Só são aceitas bases de `docker.io/library/python:` e
`mcr.microsoft.com/playwright/` (mais o que estiver em `ORKAFLOW_CONTAINER_ALLOWED_BASES`, separado por vírgula) e a
memória vai até 4g e as CPUs até 2. O servidor só precisa de Podman e de acesso de rede ao registro da imagem.

## 4. Ligar no backend (só quando a máquina estiver estável)

- `CREDENTIAL_POOL_ENABLED=true` no App Service e os pools cadastrados na aba **Containers**. Desligado, tudo se
  comporta como hoje.
- Comece com **uma automação** de teste apontada para o runner Linux, com 1 usuário livre no pool.

## 5. O que conferir primeiro (nesta ordem)

1. `systemctl status orkaflow-worker` ativo; runner **Online** no painel.
2. Rode uma task simples. Na aba **Containers** o container aparece como *Rodando* e, ao terminar, em *Destruídos*.
3. Durante a task, no servidor: `findmnt -T /dev/shm/orkaflow-run` mostra `tmpfs`, e **nenhum** `task.json` em
   `/opt/orkaflow/tmp/run/`. Ao final, `ls /dev/shm/orkaflow-run` vazio.
4. `sudo -iu orka podman ps -a` vazio depois que as tasks terminam (container não sobra).
5. Task com pool de 1 usuário: duas tasks juntas, a segunda fica *Aguardando usuário livre* e só roda quando a primeira
   libera. Conferir que a credencial não aparece em log nem em print.
6. Botão **Parar** na aba Containers: task vira cancelada, container some, usuário volta a ficar livre em segundos.
7. Reinicie o serviço no meio de uma task: ao subir, o worker destrói o container órfão (aparece no log como "Container órfão destruído na partida") e o
   usuário do pool volta a ficar livre. **Ainda não medi quanto tempo isso leva fora do WSL**: anote o tempo.

## 6. Já provado no WSL (não repetir de início)

- Segredos só em tmpfs; `in/` e a raiz do container somente leitura; sem variável sensível no ambiente do robô.
- `chown`, `mount` e socket raw negados; fork limitado a 512 processos; memória limitada a 2 GB; sem acesso às pastas de
  outras tasks nem ao socket do engine.
- Guarda de disco: passou do teto, o container recebe SIGKILL e a task termina em erro com o motivo no log. **É rede de
  segurança, não cota**: em disco rápido o robô ainda gravou ~1,4 GB além de um teto de teste de 300 MB antes de morrer.

## 7. Só se prova aqui

- **Cota de disco de verdade:** coloque `/opt/orkaflow/tmp` numa partição ou volume próprio (ou com quota de projeto),
  para que um robô descontrolado nunca encha o disco do sistema.
- **Disputa por usuário no SQL Server real** (a prova feita foi em SQLite): rode duas tasks do mesmo pool ao mesmo tempo
  em horário de baixo uso e confirme que nunca saem duas com a mesma credencial.
- **Carga:** suba de 1 para 5, 10 e 20 containers e acompanhe CPU, memória e o tempo de início (no WSL o primeiro start
  levou dezenas de segundos). Defina o limite de vagas pelo que a máquina aguenta, não pelo teto de 20.
- **Rede:** o container usa a rede do servidor. Confirme que alcança só o que o robô precisa (SAP, API) e, se a política
  da empresa exigir, restrinja por firewall do host. O servidor está atrás de inspeção HTTPS com CA interna: a raiz
  precisa estar confiável **dentro da imagem** também (não só no host).

## 8. Voltar atrás

Remova o drop-in (`systemctl revert orkaflow-worker`) e reinicie: o worker volta ao modo atual. No backend, desligue
`CREDENTIAL_POOL_ENABLED`. As tabelas novas são aditivas e podem ficar.
