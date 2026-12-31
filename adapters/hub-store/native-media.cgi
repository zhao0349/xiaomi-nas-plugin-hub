#!/bin/sh
# Firmware FastCGI supplies USER only after NAS_AUTH_METHOD=3 authentication.
# The redirect is constant. Never interpolate request data or credentials here.
case "$REQUEST_METHOD" in
    GET|HEAD)
        if [ -n "$XMHUB_MEDIA_OWNER" ] && [ "${USER#u}" = "$XMHUB_MEDIA_OWNER" ]; then
            printf 'Status: 200\r\nX-Accel-Redirect: /__xmhub_sdk_file\r\nCache-Control: no-store\r\n\r\n'
            exit 0
        fi ;;
esac
printf 'Status: 403\r\nContent-Length: 0\r\nCache-Control: no-store\r\n\r\n'
