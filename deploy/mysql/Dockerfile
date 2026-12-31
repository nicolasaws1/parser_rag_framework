# MySQL 8.4 com suporte, para a CPU do servidor (só SSE2).
#
# As imagens oficiais atuais do MySQL usam Oracle Linux 9, que exige x86-64-v2 e
# não liga aqui. A última oficial em Oracle Linux 8 parou na 8.4.0 (maio de 2024).
# Esta parte dela, pelo entrypoint e pelas bibliotecas, e troca só o MySQL pelos
# pacotes atuais da Oracle para Oracle Linux 8, com a assinatura conferida.
#
# Atualizar, a cada versão nova da linha 8.4:
#   1. ver a versão em https://repo.mysql.com/yum/mysql-8.4-community/el/8/x86_64/
#   2. trocar MYSQL_VERSAO aqui
#   3. bash deploy/supabase/backup.sh
#   4. sudo docker compose build mysql && sudo docker compose up -d mysql
FROM mysql:8.4.0-oraclelinux8
ARG MYSQL_VERSAO=8.4.13.1-1.el8
# --nodeps: os pacotes pedem systemd e Perl, que o contêiner não usa. A única
# biblioteca que falta na imagem é a numactl-libs; o ldd confere no fim.
RUN set -eux; \
    mkdir /tmp/rpm; cd /tmp/rpm; \
    for p in common client-plugins client icu-data-files server; do \
      curl -fsSLO "https://repo.mysql.com/yum/mysql-8.4-community/el/8/x86_64/mysql-community-$p-$MYSQL_VERSAO.x86_64.rpm"; \
    done; \
    curl -fsSL -o chave https://repo.mysql.com/RPM-GPG-KEY-mysql-2025; \
    rpm --import chave; \
    for f in *.rpm; do rpm -K "$f" | tee /dev/stderr | grep -q 'digests signatures OK'; done; \
    rm -f /etc/yum.repos.d/mysql-*.repo; \
    microdnf install -y numactl-libs; microdnf clean all; \
    rpm -e --nodeps mysql-community-server-minimal; \
    rpm -i --nodeps *.rpm; \
    cd /; rm -rf /tmp/rpm /var/lib/mysql /etc/my.cnf.rpmsave; \
    mkdir -p /var/lib/mysql /var/lib/mysql-files /var/run/mysqld; \
    chown mysql:mysql /var/lib/mysql /var/lib/mysql-files /var/run/mysqld; \
    chmod 1777 /var/lib/mysql /var/run/mysqld; chmod 750 /var/lib/mysql-files; \
    rpm -q mysql-community-server | grep -F "$MYSQL_VERSAO"; mysqld --version; \
    ! ldd /usr/sbin/mysqld /usr/bin/mysql /usr/bin/mysqldump /usr/bin/mysqladmin | grep 'not found'
COPY my.cnf /etc/my.cnf
