set -eu
umask 077

rental_hash=$(printf '%s' "$REDIS_RENTAL_PASSWORD" | sha256sum)
iot_hash=$(printf '%s' "$REDIS_IOT_PASSWORD" | sha256sum)
acl_file=/tmp/redis-users.acl

cat > "$acl_file" <<ACL
user default off
user rental on #${rental_hash%% *} ~rental:* &__keyspace@0__:rental:* +ping +get +set +del +psubscribe +punsubscribe
user iot on #${iot_hash%% *} ~iot:* +ping +get +set +del +mset +hget +hset +eval +time
ACL
chown redis:redis "$acl_file"

exec docker-entrypoint.sh redis-server --aclfile "$acl_file" --appendonly yes --notify-keyspace-events Kx
