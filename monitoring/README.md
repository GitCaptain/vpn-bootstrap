# Мониторинг VPN

Healthchecks.io и WatchCat ждут сигналов об успешных проверках. Сами
проверки выполняются на VPS и на домашнем устройстве. Для каждой проверки
можно указать свой Ping URL. Адрес определяет сервис, поэтому в одном
файле можно смешивать оба варианта.

Для Healthchecks.io начальные настройки VPS — период 1 минута и запас
2 минуты. Для дома — период 5 минут и запас 5 минут. В WatchCat создай
монитор типа Cron и выбери допустимый период с учётом того, что VPS
проверяется каждую минуту, а домашнее устройство по примеру ниже —
каждые 5 минут. Если сигнал пропал, сервис уведомит через выбранную
интеграцию.

## Данные мониторинга

Скрипты отправляют пустой HTTPS POST на `hc-ping.com` или HTTPS GET
без тела на `watchcat.io` с постоянным `User-Agent`. Сервис видит
исходный публичный IP (VPS или домашней сети), время, тип запроса и какой
check получил сигнал. Он также хранит названия, которые ты задаёшь в проекте.
Ключи VPN, вывод команд, адреса посещаемых сайтов и IP, полученный в
тестовом запросе, остаются вне сигналов. Утечка Ping URL позволила бы
отправлять ложные сигналы для этой проверки. Храни JSON с правами `0600`
вне Git. Для пингов достаточно исходящего HTTPS на хост выбранного сервиса.

- Healthchecks.io. [Данные сервиса](https://healthchecks.io/privacy/), [уведомления Telegram](https://healthchecks.io/integrations/telegram/).
- WatchCat. [Настройка Cron-монитора](https://watchcat.io/docs/getting-started/first-cron-monitor), [уведомления Telegram](https://watchcat.io/docs/integrations/telegram).

## Сервер

Установщик использует Python 3 на рабочем компьютере и Ubuntu VPS.
Создай проверки `vps`, `xray`, `amnezia` и `ru_egress`. Можно указать только
нужные. Например, `amnezia` имеет смысл подключать после установки
AmneziaWG официальным приложением, а `ru_egress` после включения общего
фильтра. Сохрани вне репозитория `~/.config/vpn-bootstrap/healthchecks.json`
и установи права `0600`. Замени строки в примере основными Ping URL вида
`https://hc-ping.com/...` или `https://watchcat.io/p/cron/...`.
Значение `null` включает проверку только в локальном журнале VPS. Можно
начать с `null` и добавить Ping URL позже тем же установщиком.

```json
{
  "vps": "PING_URL_FOR_VPS",
  "xray": "PING_URL_FOR_XRAY",
  "amnezia": "PING_URL_FOR_AMNEZIA",
  "ru_egress": "PING_URL_FOR_RU_FILTER"
}
```

При развёртывании добавь аргумент `--monitoring-config "$HOME/.config/vpn-bootstrap/healthchecks.json"`
к обычной команде `bootstrap.sh`. Для существующего VPS запусти с рабочего
компьютера только установщик мониторинга. Он использует существующий SSH
ключ и проверяет известный SSH host key.

```bash
bash bin/setup-vpn-monitoring.sh VPS_IP vpnadmin "$HOME/.ssh/vpnadmin" \
  "$HOME/.config/vpn-bootstrap/healthchecks.json" 22
```

Если мониторинг уже установлен, Ping URL можно добавить прямо на VPS в
`/etc/vpn-monitor/healthchecks.json` через `sudoedit`. Таймер подхватит
изменения при следующем запуске. Для немедленной проверки с отправкой
сигналов запусти `sudo systemctl start vpn-monitor.service`.

`vps` сигнализирует о доступном диске и работе таймера. `xray` проверяет
контейнер и локальный TCP-порт. `amnezia` проверяет контейнер, UDP-порт и
интерфейс туннеля. Для контейнеров отслеживается увеличение `RestartCount`.
`ru_egress` проверяет таймеры, актуальность GeoIP и наличие правил IPv4/IPv6
в работающих контейнерах. Положительные и отрицательные результаты остаются
в журнале VPS. Статус можно проверить без отправки сигнала.

```bash
sudo python3 /usr/local/libexec/vpn-monitor/server.py check
sudo journalctl -u vpn-monitor.service -n 30
sudo systemctl disable --now vpn-monitor.timer
```

Последняя команда останавливает автоматическую проверку. Пауза в панели
выбранного сервиса отключает уведомления на время обслуживания.

## Домашнее устройство

Подойдёт постоянно включённый компьютер, с которого публичный IP VPS
доступен напрямую. Подготовь отдельные клиентские профили Xray и
AmneziaWG для этого устройства. Сохрани их вместе с JSON с правами `0600`
вне Git. `expected_ipv4` — публичный **IP выхода** VPS. `healthchecks`
необязателен и принимает Ping URL обоих сервисов. Без него результат
выводится локально. Для дома используй другие Ping URL, чтобы сигнал от
VPS не скрывал сбой внешнего подключения.

```json
{
  "expected_ipv4": "203.0.113.10",
  "xray_profile": "/etc/vpn-monitor-home/xray.json",
  "amnezia_profile": "/etc/vpn-monitor-home/amnezia.conf",
  "healthchecks": {
    "xray": "PING_URL_FOR_HOME_XRAY",
    "amnezia": "PING_URL_FOR_HOME_AMNEZIA"
  }
}
```

Xray использует `sing-box` 1.14 и `curl` на Linux или macOS. Пробный
SOCKS-порт слушает только `127.0.0.1`. Для AmneziaWG нужен Linux с модулем
AmneziaWG, командами `awg`, `awg-quick`, `ip`, `unshare`, `nsenter` и запуск
от root. Поддерживается экспорт `.conf` с отдельным IPv4-адресом peer.
В `AllowedIPs` тестового peer должен попадать `1.0.0.1`, например через
`0.0.0.0/0`.
Проверка создаёт временный интерфейс в отдельном сетевом пространстве.
Домашний маршрут и DNS остаются прежними. Для проверки только Xray убери
`amnezia_profile` и `healthchecks.amnezia` из JSON и запускай без `sudo`.

```bash
sudo python3 monitoring/home.py --config /etc/vpn-monitor-home/config.json
```

После ручной проверки на Linux можно добавить в root crontab, указав свой
абсолютный путь к репозиторию. Убедись, что `sing-box` и `awg` доступны в PATH.

```cron
*/5 * * * * flock -n /run/vpn-monitor-home.lock /usr/bin/python3 /opt/vpn-bootstrap/monitoring/home.py --config /etc/vpn-monitor-home/config.json
```

Обе проверки делают отдельный HTTPS-запрос и сверяют IP выхода. Этот
запрос проверяет доступность туннеля и маршрутизацию IPv4. Наблюдение
за DNS и IPv6 при необходимости потребует отдельных проб.
