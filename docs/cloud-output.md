# Облачная выгрузка Story Nexus Studio

## Контракт
Google Drive остаётся источником медиа. По умолчанию готовые файлы также выгружаются туда. Альтернативный выход задаётся отдельными workflow inputs: output_provider, output_path, output_required_bytes. Манифесты V8/V8.1 не меняются. Montage создаёт папку _RENDER_OUTPUT_<project> (для предпросмотра суффикс _PREVIEW); Ambient пишет мастер и метаданные в выбранный путь. Не используйте одинаковый путь для разных проектов с одинаковыми именами файлов.

## Настройка (на доверенном компьютере)
1. Установите актуальный rclone: https://rclone.org/downloads/ .
2. Сохраните резервную копию действующего rclone.conf в безопасном месте. Не удаляйте remote gdrive.
3. Запустите интерактивное rclone config. Создайте только нужные remote с точными именами из таблицы.

| Имя remote | Тип | Что потребуется |
|---|---|---|
| mega | mega | Аккаунт MEGA, совместимый с rclone. https://rclone.org/mega/ |
| koofr | koofr | Email и пароль приложения Koofr. https://rclone.org/koofr/ |
| blomp | S3 или Swift (OpenStack) | Аккаунт Blomp и параметры Swift из личного кабинета; в rclone выберите Blomp Cloud Storage. https://rclone.org/swift/ |
| webdav | webdav | HTTPS URL доверенного сервера, vendor и отдельный пароль приложения. https://rclone.org/webdav/ |

4. Проверьте rclone listremotes локально. Для Blomp укажите существующий контейнер из личного кабинета и папку, например container/Exports; допускаются @ и + в имени контейнера. Для остальных — Folder/Subfolder. Названия пути латиницей, без '..', двоеточий и начального '/'.
5. Найдите конфигурационный файл через rclone config file. В настройках **story-nexus-render → Settings → Secrets and variables → Actions** обновите существующий секрет RCLONE_CONFIG полным содержимым объединённого файла (или его base64-представлением). Не публикуйте файл в репозитории, не вставляйте в чат. rclone obscure не является шифрованием. Не используйте пароль основного аккаунта, если доступен отдельный пароль приложения. Зашифрованный rclone.conf без дополнительной настройки не поддерживается.
6. Сохраните действующие секреты Drive, Telegram и прочие настройки. GitHub PAT для Studio должен иметь Actions read/write только в нужном репозитории.

## Blomp без замены Google Drive (рекомендуется)
Создайте новый Actions secret BLOMP_RCLONE_CONFIG, содержащий только раздел [blomp] из отдельно настроенного файла rclone.conf. Тип s3 (предпочтительно отдельный ключ приложения) или swift, HTTPS endpoint из официальной инструкции Blomp. Не добавляйте в этот секрет раздел gdrive. Действующий RCLONE_CONFIG не редактируйте. Все три workflow присоединяют раздел к временной конфигурации только при выборе Blomp. Если [blomp] уже присутствует в RCLONE_CONFIG, используйте только один способ: отдельный секрет или объединённый файл. Не дублируйте remote. Для Blomp путь начинается с точного имени Bucket (S3) или контейнера (Swift) из кабинета, затем /Histoviva/Exports. Не размещайте пароль или конфигурацию в манифесте или журнале.

### S3 (предпочтительно)
В кабинете Blomp создайте отдельный S3 key с чтением, записью и удалением, по возможности ограниченный папкой Histoviva. В GitHub Secret BLOMP_RCLONE_CONFIG вставьте только этот раздел, заменив два заполнителя непосредственно в GitHub:
```ini
[blomp]
type = s3
provider = Other
env_auth = false
access_key_id = YOUR_ACCESS_KEY_ID
secret_access_key = YOUR_SECRET_ACCESS_KEY
endpoint = https://storage.blomp.com
region = us-east-1
force_path_style = true
no_check_bucket = true
```
Не меняйте RCLONE_CONFIG. Bucket скопируйте из страницы S3 keys. Ограничение по папке ключа должно включать весь путь выгрузки и тестовый файл. Точный свободный объём S3 может не сообщать; в этом случае смотрите кабинет Blomp.

## Проверка
В Montage/Ambient откройте GitHub/Drive, выберите облако результата, путь и оценку минимального свободного объёма (десятичные ГБ). Нажмите «Проверить подключение и место», затем «Обновить результат». Это запускает cloud_check.yml, не рендер. Проверка пишет, читает и удаляет уникальный маленький файл. Если провайдер возвращает rclone about, показывается фактический свободный объём; иначе он неизвестен. Недостаточный известный объём блокирует рендер. Неизвестный объём не гарантирует успешную выгрузку. Операции, хранение и трафик могут быть платными.

Сохраните конфигурацию. Выбор альтернативного облака относится к текущему производственному сеансу; после перезагрузки проверьте выбор снова. Не используйте альтернативные направления для пакетной очереди Ambient. При недостатке локального диска rclone rcat может потребовать временное локальное буферирование у некоторых провайдеров; для длинных мастеров проверьте ограничения размера, трафика и свободного диска. Автоматические публичные ссылки для альтернативных remote не создаются.

## DeepCloud
Сервис доступен из Studio по отдельной ссылке для ручной загрузки готового результата: https://deepcloud.space/ . Публичная документация API/WebDAV/S3 для автоматизированной выгрузки не найдена. Не используйте внутренние запросы браузера и не передавайте пароль DeepCloud раннеру. Автоматический маршрут будет возможен после подтверждения официального протокола.

## Откат
Выберите Google Drive. Старые workflow dispatch без дополнительных inputs продолжают использовать стандартный маршрут. В случае ошибки проверьте отчёт конкретного запуска; не запускайте дорогой рендер повторно без проверки конфигурации.


## Verified Blomp S3 MP4 roundtrip — 2026-12-06

At renderer commit `3118cdcaba2ac3e5d720f28c3d07a8c9b38dea0d`, the manual [Blomp MP4 smoke test](https://github.com/ZermeXX/story-nexus-render/actions/runs/47701100660), [CI #103](https://github.com/ZermeXX/story-nexus-render/actions/runs/47700961730) and [regression #95](https://github.com/ZermeXX/story-nexus-render/actions/runs/47700961799) completed successfully. The smoke job reported real S3 upload and download verified, matching SHA-256 and full audio/video decoding. Synthetic MP4: 5.0 s, 1280x720, H.264/AAC, 1,730,458 bytes. SHA-256: `27cb8cf9798b48ff2ace6bd634076a207aee9d7e23ecf7aeb94785395df904c6`. [Downloaded video and integrity report artifact](https://github.com/ZermeXX/story-nexus-render/actions/runs/47701100660/artifacts/16008668187) (expires 2026-12-13). This establishes the Blomp roundtrip, not a new Google Drive test or a production-length render. Keep existing Google Drive configuration and explicit provider selection; never expose credentials in browser payloads or logs.
