# Установка из локального комплекта

На компьютере сборки нужен интернет для получения зависимостей. Целевой Linux x86-64 должен иметь установленный Docker Engine и Compose v2. Сборку выполняют из проверенного checkout согласованной ревизии. [Подготовка компьютера](PRODUCTION_INSTALLATION.md)

```sh
export RETAIL_CONFIG=/srv/uchet-shop/site.env
ops/retail/deploy/retail-deploy.sh build
ops/retail/deploy/retail-deploy.sh package /srv/uchet-rc2-package
```

| Файл | Назначение |
| --- | --- |
| `source.tar.gz` | Точный архив Git с шаблонами, патчем, инструкциями и перечнем лицензий в `docs/`. |
| `images.tar.gz` | Образы приложения, MariaDB и Redis для Docker Engine. |
| `offline.compose.json` | Локальные теги образов и `pull_policy: never` для каждого сервиса. |
| `RELEASE-MANIFEST.json` | SHA исходников, ссылки, идентификаторы и доступные digest образов. |
| `SHA256SUMS` | Контрольные суммы четырёх файлов. Проверяйте после переноса. |

Передайте папку целиком на компьютер магазина по доверенному каналу. Секреты, TLS-ключи, реальные таблицы и копии бизнеса создаются отдельно. Excel-шаблон скачивается из раздела «Импорт и экспорт Excel» на новом сайте. [Работа с программой](USER_GUIDE.md) · [Лицензии](DEPENDENCIES_AND_LICENSES.md)

```sh
cd /srv/uchet-rc2-package
sha256sum -c SHA256SUMS
docker load --input images.tar.gz
mkdir -p /srv/uchet-source
tar -xzf source.tar.gz -C /srv/uchet-source
cd /srv/uchet-source
export RETAIL_CONFIG=/srv/uchet-shop/site.env
export RETAIL_OFFLINE_OVERRIDE=/srv/uchet-rc2-package/offline.compose.json
ops/retail/deploy/retail-deploy.sh init
ops/retail/deploy/retail-deploy.sh business
ops/retail/deploy/retail-deploy.sh start
ops/retail/deploy/retail-deploy.sh status
```

После запуска проверьте вход под двумя учётными записями, продажу синтетического артикула, отчёт и копию. Полная приёмка предполагает отдельный Docker Engine без исходных образов и томов, при отключённом внешнем сетевом доступе. [Проверка на оборудовании магазина](GO_LIVE_CHECKLIST.md)

В передаваемой папке `OWNER/` находятся руководство, чек-лист, список лицензий, пустой Excel-шаблон и отдельно помеченный синтетический пример. Для этих файлов есть собственный `OWNER/SHA256SUMS`. Проверьте его из каталога `OWNER`.
