# Развёртывание тестового экземпляра

Проверенный стенд использует Bench, MariaDB, Redis, Node и Python на Linux. Версии и ревизии перечислены в [versions.env](../ops/retail/versions.env). Поддерживаемые способы установки описаны в [README ERPNext](../README.md). Рабочий checkout ERPNext — корень этого репозитория, приложение магазина находится в `apps/retail_management`.

## Существующий Bench

Подключайте приложения только к Bench проекта. Установите Python 3.14.10, Node 24.22.3, Yarn 1.22.22, Bench 5.31.1, uv, MariaDB 11.8 и Redis 8. Установите клиент MariaDB с `mariadb-dump` и заголовки для mysqlclient. Команды вводятся из корня UCHET_PROECT. Задайте путь к Bench и имя нового сайта по [примеру](../ops/retail/retail.env.example).

```bash
cp ops/retail/retail.env.example ops/retail/retail.env
# Укажите фактический Bench, имя нового сайта и, при необходимости, сокет.
source ops/retail/retail.env
ops/retail/retail.sh attach
ops/retail/retail.sh new-demo
ops/retail/retail.sh build
```

`new-demo` запрашивает пароли штатными средствами Bench, создаёт собственную базу, ставит ERPNext и включает синтетическую конфигурацию магазина перед установкой расширения. Режим `retail_demo` предназначен для изолированного сайта. Для сайта с реальными данными оставляйте этот флаг выключенным.

## Новый компьютер

Создайте выделенный Bench с официальным Frappe. На чистом компьютере после установки системных зависимостей:

```bash
bench init --python /path/to/python3.14 --frappe-branch develop /path/to/retail-bench
cd /path/to/retail-bench
git -C apps/frappe fetch origin 777831e79bdb0b5b8e52758ae86c3514c3da6447
git -C apps/frappe checkout --detach 777831e79bdb0b5b8e52758ae86c3514c3da6447
bench setup requirements
bench setup procfile
```

После этого выполните команды подключения из checkout UCHET_PROECT. Зафиксируйте ревизию самого checkout при переносе. Указанные версии Python и JS проверены на облачном стенде. Полный `bench init` с нуля и контейнерная сборка в этапе 2 отдельно не проверялись. Использован уже настроенный Bench с локальными MariaDB и Redis, поэтому Compose не требуется для этого стенда.

## Запуск, остановка и проверка

На обычной локальной машине запустите MariaDB. Из каталога Bench выполните `bench start` в отдельном терминале. Он поднимает сервер разработки, Redis из Procfile, фоновые процессы и планировщик. Остановка — Ctrl+C в том же терминале. Если Redis уже управляется внешним сервисом, скорректируйте Procfile, чтобы исключить повторный запуск на тех же портах.

В облачном стенде уже есть MariaDB по сокету `/workspace/erp-bench/db.sock`, Redis на портах 11000/13000 и фоновые службы Bench. Проверочный HTTP-сервер запущен на 8300 командой:

```bash
cd /workspace/erp-bench
bench --site retail-stage2.localhost serve --host 127.0.0.1 --port 8300 --noreload
```

Включить обработку запланированных задач пилота можно через `bench --site retail-stage2.localhost enable-scheduler`. Наличие worker и состояние планировщика показывает `bench doctor`. Команда `ops/retail/retail.sh status` проверяет приложения, фоновые службы и HTTP. Внешний production-доступ настраивается отдельным HTTPS reverse proxy и обслуживаемыми процессами, с закрытыми портами БД и Redis.

## Обновление

Создайте резервную копию и проверьте её восстановление на другом сайте. Сначала примените новые закреплённые ревизии на копии, затем выполните установку зависимостей, сборку ресурсов и `ops/retail/retail.sh migrate`. Повторите приёмку прав, POS, FIFO и восстановления. Перед обновлением на рабочем сайте запланируйте остановку пользовательских операций и сохраните исходную пару ревизий вместе с копией. Обратный переход после необратимых миграций выполняется через восстановление копии на прежней версии.
