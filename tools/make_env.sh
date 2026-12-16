#!/bin/sh
# Создаёт .env из .env.example со случайными токенами. Существующий .env не трогает.
set -eu
[ -f .env ] && exit 0
while IFS= read -r line; do
    case "$line" in
        TOKEN_*=*) echo "${line%%=*}=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')" ;;
        *) echo "$line" ;;
    esac
done < .env.example > .env
echo ".env создан: токены сгенерированы, LLM_API_KEY нужно вписать вручную"
