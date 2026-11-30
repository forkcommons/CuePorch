#!/usr/bin/env bash
set -euo pipefail

WP_USER=admin
WP_EMAIL=admin@example.com
WP_PASS=$(openssl rand -hex 16)
echo "::add-mask::$WP_PASS"

docker network create cueporch-wp-net >/dev/null
docker volume create cueporch-wp-html >/dev/null

docker run -d --name cueporch-db --network cueporch-wp-net \
  -e MARIADB_DATABASE=wordpress \
  -e MARIADB_USER=wordpress \
  -e MARIADB_PASSWORD=wordpress \
  -e MARIADB_ROOT_PASSWORD=rootpass \
  mariadb:11.4

docker run -d --name web --network cueporch-wp-net \
  -p 127.0.0.1:8088:80 \
  -e WORDPRESS_DB_HOST=cueporch-db:3306 \
  -e WORDPRESS_DB_USER=wordpress \
  -e WORDPRESS_DB_PASSWORD=wordpress \
  -e WORDPRESS_DB_NAME=wordpress \
  -v cueporch-wp-html:/var/www/html \
  -v "$PWD/integrations/wordpress/cueporch-video:/var/www/html/wp-content/plugins/cueporch-video:ro" \
  wordpress:7.0-php8.3-apache

wpcli() {
  docker run --rm --volumes-from web --network cueporch-wp-net --user 33:33 \
    -e WORDPRESS_DB_HOST=cueporch-db:3306 \
    -e WORDPRESS_DB_USER=wordpress \
    -e WORDPRESS_DB_PASSWORD=wordpress \
    -e WORDPRESS_DB_NAME=wordpress \
    wordpress:cli-php8.3 wp "$@"
}

for _ in {1..60}; do
  if docker exec web test -f /var/www/html/wp-config.php; then break; fi
  sleep 2
done
docker exec web test -f /var/www/html/wp-config.php


for _ in {1..60}; do
  if wpcli db query 'SELECT 1' >/dev/null 2>&1; then break; fi
  sleep 2
done
wpcli db query 'SELECT 1' >/dev/null

wpcli core install --url=http://127.0.0.1:8088 --title="CuePorch Test" --admin_user="$WP_USER" --admin_password="$WP_PASS" --admin_email="$WP_EMAIL" --skip-email
wpcli plugin install woocommerce --version=11.2.0 --activate
wpcli theme install storefront --version=4.6.0 --activate
wpcli plugin activate cueporch-video
wpcli option update woocommerce_coming_soon no

PRODUCT_ID=$(wpcli wc product create --name="CuePorch Test Product" --type=simple --status=publish --regular_price=10 --user=1 --porcelain)

docker exec web sh -c 'mkdir -p /var/www/html/wp-content/uploads/cueporch && printf %s "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=" | base64 -d > /var/www/html/wp-content/uploads/cueporch/tiny1.png && printf %s "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=" | base64 -d > /var/www/html/wp-content/uploads/cueporch/tiny2.png && chown -R 33:33 /var/www/html/wp-content/uploads/cueporch'

IMG1=$(wpcli media import /var/www/html/wp-content/uploads/cueporch/tiny1.png --porcelain --user=1)
IMG2=$(wpcli media import /var/www/html/wp-content/uploads/cueporch/tiny2.png --porcelain --user=1)

wpcli post meta update "$PRODUCT_ID" _thumbnail_id "$IMG1" --user=1
wpcli post meta update "$PRODUCT_ID" _product_image_gallery "$IMG2" --user=1

{
  echo "CUEPORCH_WOO_STOREFRONT=http://127.0.0.1:8088"
  echo "CUEPORCH_WOO_DISPOSABLE=1"
  echo "CUEPORCH_WOO_PRODUCT_ID=$PRODUCT_ID"
  echo "CUEPORCH_WOO_USERNAME=$WP_USER"
  echo "CUEPORCH_WOO_PASSWORD=$WP_PASS"
} >> "$GITHUB_ENV"
