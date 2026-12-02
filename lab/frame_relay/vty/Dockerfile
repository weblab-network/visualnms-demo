ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
RUN apk add --no-cache openssh-server busybox-extras doas
COPY device-shell ll2s-shell readonly-cli.py /usr/local/libexec/
COPY start-vty.py /usr/local/sbin/visualnms-start-vty
RUN chmod 755 /usr/local/libexec/device-shell /usr/local/libexec/ll2s-shell /usr/local/libexec/readonly-cli.py /usr/local/sbin/visualnms-start-vty \
    && printf '%s\n' /usr/local/libexec/device-shell /usr/local/libexec/readonly-cli.py >> /etc/shells \
    && mkdir -p /etc/doas.d \
    && if test -x /usr/local/bin/ll2sh; then \
         echo 'permit nopass visualnms as root cmd /usr/local/libexec/ll2s-shell args' > /etc/doas.d/visualnms.conf; \
         inspect_as=root; \
       else test -x /usr/bin/vtysh && inspect_as=frr; fi \
    && echo "permit nopass observer as $inspect_as cmd /usr/local/libexec/readonly-cli.py args --query" >> /etc/doas.d/visualnms.conf \
    && chmod 600 /etc/doas.d/visualnms.conf
