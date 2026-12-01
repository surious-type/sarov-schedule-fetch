# Google Calendar: автоматическая синхронизация

Workflow **Sync Google Calendar** использует опубликованный снимок schedule-data, закрепляет SHA и сверяет одну неделю. Запуск каждый час на 40-й минуте UTC, после публикации расписания. При ручном запуске по умолчанию dry-run. Плановая синхронизация календарей не запускается до явной установки ENABLE_CALENDAR_SYNC=true. Не требуется OpenAI API.

## Настройка
1. В Google Cloud Console включите Google Calendar API в отдельном проекте, создайте отдельный service account и, если политика проекта позволяет, JSON-ключ. Не выдавайте ему IAM-роли проекта и не включайте domain-wide delegation. Используется scope calendar.events, а доступ ограничивается ACL календарей.
2. В настройках каждого из трёх существующих Google Calendar поделитесь им с email service account с правом «Внесение изменений в мероприятия». Не предоставляйте доступ к primary. Если Google Workspace запрещает такое внешнее предоставление прав, не обходите ограничение: потребуется согласованная OAuth-конфигурация.
3. В Settings → Secrets and variables → Actions добавьте четыре repository secrets: GOOGLE_SERVICE_ACCOUNT_JSON (содержимое ключа), CALENDAR_CLASSES, CALENDAR_PRACTICE, CALENDAR_MEETINGS (соответствующие ID). Не размещайте их в Git, логах или сообщениях.
4. После merge запустите Actions → Sync Google Calendar → Run workflow, apply=false. Убедитесь, что все три календаря доступны, ожидаемые действия корректны, нет неоднозначностей.
5. Переведите старую задачу ChatGPT в режим мониторинга, чтобы исключить параллельные записи. Установите repository variable ENABLE_CALENDAR_SYNC=true. Запустите workflow вручную с apply=true и проверьте итоговый статус и sync-state.json. Затем запланированные запуски автоматически применяют изменения. Для аварийной остановки уберите переменную (плановые календарные записи прекратятся, ручной dry-run останется доступен).

Состояние сохраняется в main: sync-state.json / processed_weeks; старые записи не удаляются, новые Google ID не записываются. Запись состояния условная по SHA, ошибки останавливают запуск. Прогресс после каждого подтверждённого изменения сохранён, повторный запуск сверяет фактические события заново. При конфликте SHA повторный запуск перечитывает актуальный файл. События без точных маркеров не удаляются; неоднозначные дубликаты требуют ручной проверки. Занятия с гостями, закрытые для редактирования и серии не изменяются автоматически.

Проверки без доступа к Google: python -m unittest discover -s tests -p test_sync_calendar.py -v.

Ссылки: https://developers.google.com/workspace/calendar/api/concepts/sharing ; https://developers.google.com/workspace/calendar/api/auth ; https://docs.github.com/en/actions/security-for-github-actions/security-guides/using-secrets-in-github-actions
