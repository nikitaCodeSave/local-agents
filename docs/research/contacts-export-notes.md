# Выгрузка контактов с заметками из iPhone и Android

Исследование к тикету [#3](https://github.com/nikitaCodeSave/local-agents/issues/3) карты
[#2](https://github.com/nikitaCodeSave/local-agents/issues/2). Вопрос: какими путями владелец
выгружает Контакты с телефона так, чтобы в файле сохранилось поле заметок (notes). Из этого поля
импорт потом сделает Факты. Термины взяты из `GLOSSARY.md`.

Дата: 2026-12-05. Версии на этот момент: iOS 17–27 (страницы Apple Support), Android и One UI
текущие.

**Как читать ссылки.** Утверждение без пометки опирается на первоисточник: документацию Apple,
Google или Samsung, RFC, спецификацию vCard 2.1 или исходники AOSP. Пометка **[вторичный]**
стоит там, где официальные документы молчат; тогда приводится лучшее найденное косвенное
свидетельство (статьи, баг-трекеры, тестовые файлы библиотек). Его надо проверить на реальной
выгрузке владельца.

---

## 1. Как notes лежат в файле: справка по форматам

| Формат | Где лежит заметка | Кодировка | Переносы строк в заметке | Свёртка длинных строк |
|---|---|---|---|---|
| vCard 2.1 | `NOTE` (раздел «Comment») | по умолчанию ASCII; меняется параметром `CHARSET=` у каждого свойства | в `ENCODING=QUOTED-PRINTABLE` как `=0D=0A` | у QP мягкий перенос: строка кончается на `=`, следующая идёт **без** пробела в начале; остальные строки сворачиваются по RFC 822 (CRLF + пробел) |
| vCard 3.0 | `NOTE` | параметр `CHARSET` убран, кодировка задаётся только MIME-заголовком; у файла `.vcf` его нет, и на практике это UTF-8 | `\n` или `\N`; `,` и `;` экранируются `\` | CRLF + пробел или таб; строки длиннее 75 символов SHOULD сворачиваться |
| vCard 4.0 | `NOTE`, может повторяться (`*`) | только UTF-8, переопределить нельзя | `\n`; экранируются `\\`, `,`, `;` | CRLF + пробел или таб, до 75 октетов; multi-octet символы MUST не разрываться |
| Google CSV | столбец `Notes` | UTF-8 | внутри поля CSV в кавычках | нет |

Источники:
- vCard 2.1: спецификация versit «vCard — The Electronic Business Card, Version 2.1», 1996
  ([копия imc.org в Web Archive](https://web.archive.org/web/2015/http://www.imc.org/pdi/vcard-21.txt)).
  Разделы «Encodings», «Character Set», «Comment» (пример `NOTE;ENCODING=QUOTED-PRINTABLE:…=0D=0A=`),
  «Binary Values». Строки Quoted-Printable «must also be limited to less than 76 characters».
  Свойства `NOTE` и `PHOTO` в 2.1 необязательны для writer'ов: «Support for this property is
  optional for vCard Writers».
- vCard 3.0: [RFC 2426](https://www.rfc-editor.org/rfc/rfc2426) §3.6.2 NOTE («Type encoding:
  8bit»), §2.6 (свёртка, 75 символов), §5 «Differences from vCard v2.1»: «The QUOTED-PRINTABLE
  inline encoding has been eliminated», «The CRLF character sequence in a text type value is
  specified with the backslash character sequence "\n"», «The [VCARD] CHARSET type parameter has
  been eliminated». Сама свёртка описана в [RFC 2425](https://www.rfc-editor.org/rfc/rfc2425) §5.8.1.
- vCard 4.0: [RFC 6350](https://www.rfc-editor.org/rfc/rfc6350) §3.1 «The charset … for vCard is
  UTF-8 … There is no way to override this», §3.2 о свёртке и разорванных UTF-8 последовательностях
  («implementations SHOULD unfold lines in such a way as to properly restore the original
  sequence»), §3.4 об экранировании, §6.7.2 NOTE.
- Google CSV: [Google Contacts Help: Import contacts](https://support.google.com/contacts/answer/15147365?hl=en&co=GENIE.Platform%3DDesktop),
  шаблон CSV: «Notes — Notes on your contact. Any text can be entered here».

---

## 2. iPhone

### 2.1. На самом iPhone: Lists → Export (iOS 17+)

**Шаги** ([Apple: Export contacts on iPhone](https://support.apple.com/guide/iphone/export-contacts-iph075ddebf2/ios)):
1. Контакты → кнопка **Lists** (или боковая панель).
2. Долгое нажатие на список, например **All Contacts**. Можно выбрать список одного аккаунта: «All iCloud», «All Gmail».
3. **Export**, отметить поля, которые войдут в файл, нажать **Done**.
4. Выбрать, куда отправить или сохранить: **Save to Files**, AirDrop, Mail. На компьютер файл
   попадает через AirDrop (на Mac), почту или облачную папку.

**Версии iOS.** У страницы Apple есть версии для iOS 17, 18, 26 и 27; для iOS 16 её нет
(редирект на оглавление). **[вторичный]** По
[Gadget Hacks](https://ios.gadgethacks.com/how-to/your-iphones-contacts-app-is-more-powerful-than-ever-with-these-killer-new-features-0385276/)
экспорт списка и фильтр полей появились в iOS 16.

**Notes.** Apple пишет только «select the fields you want to include» и не говорит, отмечены ли
заметки по умолчанию. **[вторичный]**
[macReports](https://macreports.com/how-to-export-your-entire-iphone-contacts-list/): «All
fields except Notes are selected by default» и совет нажать **Select All Fields**. Тот же порядок
шагов («Select All Fields», затем Done) даёт [tinyapps.org](https://tinyapps.org/blog/ios-backup-export-contacts.html).
→ **Это главный способ молча потерять заметки на iPhone.** В инструкции для владельца нужен
явный шаг «нажмите Select All Fields / включите Notes».

**Формат.** Один файл `.vcf` с vCard 3.0, обычно `All Contacts.vcf`. Apple версию не
документирует. **[вторичный]** Реальные выгрузки iPhone начинаются с `VERSION:3.0` и
`PRODID:-//Apple Inc.//iPhone OS <версия>//EN`
([пример iOS 18.1.1](https://contato.tavaresrepair.com/contato.vcf); тестовый файл ez-vcard
[John_Doe_IPHONE.vcf](https://github.com/mangstadt/ez-vcard/blob/master/src/test/resources/ezvcard/io/text/John_Doe_IPHONE.vcf)
с `PRODID:-//Apple Inc.//iOS 5.0.1//EN`).

**Контактные данные** (по тем же образцам, [вторичный]): `N`, `FN`, `ORG`, `TITLE`, `EMAIL`,
`TEL`, `ADR`, `URL`, `BDAY`, `IMPP`, `X-SOCIALPROFILE`, `PHOTO` (base64 внутри файла, идёт
последним). Свои подписи полей Apple пишет группами: `item1.TEL:…` + `item1.X-ABLabel:…`.

**Охват.** В «All Contacts» попадают все аккаунты на телефоне: iCloud, «On My iPhone», Gmail,
Exchange. Это единственный путь, который захватывает контакты, не синхронизированные с iCloud.

### 2.2. На iPhone: Share Contact для одного контакта

Шаги: Контакты → контакт → **Share Contact** → «choose the fields you want to share» → Done →
Messages/Mail ([Apple: Add and use contact information on iPhone](https://support.apple.com/en-mt/guide/iphone/iph3e0ca2db/ios)).
Про заметки Apple молчит. **[вторичный]** Ветки Apple Community разных лет пишут, что при
«Share Contact» заметки в vCard не попадают («Notes in contacts do not transfer when sharing»,
discussions.apple.com/thread/252313713 и 2775867; сейчас эти ветки открываются редиректом на
support.apple.com, текст брали из поисковой выдачи). С фильтром полей (iOS 16+) это, видимо, то
же поведение «Notes выключены по умолчанию», что и в 2.1. **Для массовой выгрузки путь не
подходит**: по одному контакту, и заметки по умолчанию теряются.

### 2.3. iCloud.com → Export vCard

**Шаги** ([Apple: Import, export, or print contacts on iCloud.com](https://support.apple.com/guide/icloud/import-export-and-print-contacts-mmfba748b2/icloud)):
1. icloud.com/contacts в браузере на компьютере, войти в Apple Account.
2. Кнопка Select menu → **Select All Contacts**.
3. Кнопка **Actions** (в части региональных версий страницы **Share**) → **Export vCard**.
   «If you select multiple contacts, Contacts exports a single vCard containing all of them».
   Файл скачивается браузером.

Условие: на iPhone включена синхронизация Контактов с iCloud. Выгружаются только iCloud-контакты.
Контакты из «On My iPhone», Gmail и Exchange сюда не попадут (**[вторичный]**,
[Univik](https://univik.com/blog/export-iphone-contacts-to-vcf/): «contacts that actually live
in a Gmail or Exchange account are not in iCloud to be pulled»). Списки (группы) vCard не
переносит ([Apple: Archive or make copies of iCloud data](https://support.apple.com/en-us/108306):
«The vCard method above copies your contacts, but not lists»).

**Notes.** Apple не говорит, попадает ли поле Note в файл, и настроек полей у экспорта нет.
**[вторичный]** Экспорт iCloud.com пишет свойство `NOTE` в каждую карточку, даже пустое
(`NOTE:` в образце из [nextcloud/contacts#413](https://github.com/nextcloud/contacts/issues/413),
2017, `PRODID:-//Apple Inc.//iCloud Web Address Book …//EN`, `VERSION:3.0`). Ответ в Apple
Community советует именно iCloud.com как обход, раз «Share Contact» на iPhone заметки не
переносит (по поисковой выдаче, ветка 252313713).

**Формат.** vCard 3.0, UTF-8, фото внутри файла (**[вторичный]**, тот же образец и Univik:
«written as vCard 3.0 with contact photos inside», имя файла `vCards.vcf`).

### 2.4. Через Mac: приложение Контакты → File → Export → Export vCard

Нужен Mac с тем же Apple Account и включёнными iCloud Contacts. Без iCloud контакты можно
синхронизировать в Finder, но об этом ниже.

**Шаги** ([Apple: Export or archive contacts in Contacts on Mac](https://support.apple.com/guide/contacts/export-or-archive-contacts-adrbdcfd32e6/mac)):
1. **Contacts → Settings → vCard**: включить **«Export notes in vCards»**, по желанию выключить
   **«Export photos in vCards»**, оставить **vCard Format: 3.0**
   ([Apple: Change vCard settings](https://support.apple.com/guide/contacts/contacts-vcard-settings-adrbk1512/mac):
   «Export notes in vCards — Include information in the Note field when you export contacts as
   vCards»; «The default format is 3.0»). Какие значения у флажков по умолчанию, Apple не пишет,
   поэтому шаг обязателен.
2. Выделить All Contacts (Cmd-A) → **File → Export → Export vCard** → Save.

**Это единственный Apple-путь, где официальная документация прямо управляет заметками.**
Формат: «Contacts exports contact information as vCard 3.0 files»
([Apple: If an app can't import vCards](https://support.apple.com/guide/contacts/if-an-app-cant-import-vcards-adrbk1526/mac)).
Вариант vCard 2.1 с выбором кодировки существует, но нужен только для старых программ и нам не
нужен. Экспорт через Numbers в CSV/Excel тоже есть, но он лишний.

**Кодировка, исторический риск.** **[вторичный]**
[Microformats wiki](http://microformats.org/wiki/vcard-implementations): Address Book 4.0.4
(Mac OS X 10.4) при не-ASCII данных писал vCard в **UTF-16 BE без BOM с CR-переводами строк**.
Как ведёт себя современный macOS, не подтверждено. Импорт должен определять кодировку (BOM,
нулевые байты), а не полагаться на UTF-8 вслепую.

### 2.5. Пути, которые не рекомендуем

- **Сторонние приложения «Export Contacts» из App Store.** С iOS 13 и macOS 13 приложению нужен
  entitlement `com.apple.developer.contacts.notes`, чтобы читать `CNContactNoteKey`. Без него
  запрос заметок падает с ошибкой `unauthorizedKeys`, а сам entitlement Apple выдаёт по
  отдельной заявке ([Apple Developer: com.apple.developer.contacts.notes](https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.developer.contacts.notes)).
  Приложение без этого разрешения выгрузит контакты **без заметок**.
- **Синхронизация в Finder** ([Apple: Sync contacts and calendars](https://support.apple.com/guide/mac-help/sync-contacts-and-calendars-mchlf24d4e49/mac)).
  Синхронизация двусторонняя («syncing adds those contacts to Contacts on your Mac» и обратно)
  и недоступна при включённых iCloud Contacts. Это противоречит решению карты «телефон не
  трогаем».
- **Печать на iCloud.com** не замена экспорту. **[вторичный]** По Apple Community
  (thread/255769928) печать не выводит Notes.

---

## 3. Android

### 3.1. Приложение Google Contacts на телефоне: Fix & manage → Export to file

**Шаги** ([Google Contacts Help: Export, back up, or restore contacts — Android](https://support.google.com/contacts/answer/7199294?hl=en&co=GENIE.Platform%3DAndroid)):
1. Приложение Контакты (Google) → внизу **Fix & manage** → **Export to file**.
   **[вторичный]** По Univik, в новых версиях пункт называется **Organize**.
2. Отметить **все** аккаунты: Google, устройство и т. п.
3. **Export to .VCF file**.

Куда сохраняется файл, Google не пишет. В эталонном приложении AOSP Contacts экспорт открывает
системный диалог сохранения (`Intent.ACTION_CREATE_DOCUMENT`) с именем по умолчанию
`contacts.vcf` ([ExportVCardActivity.java](https://android.googlesource.com/platform/packages/apps/Contacts/+/refs/heads/main/src/com/android/contacts/vcard/ExportVCardActivity.java),
[donottranslate_config.xml](https://android.googlesource.com/platform/packages/apps/Contacts/+/refs/heads/main/res/values/donottranslate_config.xml)).
Владелец сам выбирает папку, обычно Downloads, и переносит файл на компьютер по USB или через
облако.

**Формат и notes в эталонной реализации AOSP** (библиотека `com.android.vcard`, первоисточник
поведения Android):
- Тип экспорта `config_export_vcard_type = default` →
  `VCARD_TYPE_DEFAULT = VCARD_TYPE_V21_GENERIC`, то есть **vCard 2.1**. В комментарии к этому типу
  сказано, что для экспорта используется UTF-8: «Uses UTF-8 for the charset as a charset for
  exporting. Note that old vCard importer outside Android cannot accept it»
  ([VCardConfig.java](https://android.googlesource.com/platform/frameworks/opt/vcard/+/refs/heads/main/java/com/android/vcard/VCardConfig.java)).
- `buildVCard()` вызывает `appendNotes()`, если тип не содержит `FLAG_REFRAIN_NOTES_EXPORT`. У
  `V21_GENERIC` этого флага нет, значит **заметки экспортируются**
  ([VCardComposer.java](https://android.googlesource.com/platform/frameworks/opt/vcard/+/refs/heads/main/java/com/android/vcard/VCardComposer.java)).
- В `appendNotes()` заметка с не-ASCII символами получает `CHARSET=UTF-8`, а заметка с не-ASCII
  **или с переводом строки** получает `ENCODING=QUOTED-PRINTABLE`. Если у контакта несколько
  заметок, каждая выходит отдельной строкой `NOTE`. В одну строку через `\n` их склеивает только
  японский тип DoCoMo
  ([VCardBuilder.java](https://android.googlesource.com/platform/frameworks/opt/vcard/+/refs/heads/main/java/com/android/vcard/VCardBuilder.java),
  `VCardConfig.onlyOneNoteFieldIsAvailable`).
- `encodeQuotedPrintable()` переводит **каждый байт** UTF-8 в `=XX` и через каждые ~67 символов
  вставляет мягкий перенос `=\r\n` **без ведущего пробела**. Поэтому кириллица в 2.1 выглядит
  так: `NOTE;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:=D0=9F=D1=80=D0=B8=…=` и продолжение на
  следующей строке.
- Фото: `PHOTO;ENCODING=BASE64;JPEG:` (в 3.0 `ENCODING=B`), base64 разбит на строки
  ([VCardBuilder.appendPhotoLine](https://android.googlesource.com/platform/frameworks/opt/vcard/+/refs/heads/main/java/com/android/vcard/VCardBuilder.java)).
- Контактные данные: имя, телефоны, relation, IM, SIP, nickname, email, адреса, организация,
  сайты, фото, заметки, события (день рождения → `BDAY`).

**Оговорка.** Google Contacts на Pixel и других телефонах закрыт и может отличаться от AOSP.
**[вторичный]** Источники расходятся:
[Univik](https://univik.com/blog/export-android-contacts-to-vcf/) (обновлено 2026-09) пишет,
что Pixel Contacts выдаёт vCard 3.0 UTF-8, а
[Contactzilla](https://contactzilla.com/blog/how-to-create-a-vcf-file) утверждает, что
встроенный экспорт Android даёт 2.1. Как выглядит выгрузка 2.1 на реальном Android, показывает тестовый файл
ez-vcard [John_Doe_ANDROID.vcf](https://github.com/mangstadt/ez-vcard/blob/master/src/test/resources/ezvcard/io/text/John_Doe_ANDROID.vcf):
`VERSION:2.1`, две строки `NOTE;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:` подряд, мягкие
переносы `=` без пробела. **Импорт должен читать обе версии.**

### 3.2. Samsung (One UI): Контакты → Управление контактами → Импорт/экспорт

**Шаги** ([Samsung UZ, рус.](https://www.samsung.com/uz_ru/support/mobile-devices/how-can-i-save-contacts-to-the-samsung-galaxy-memory-card/),
Android 9–12; [Samsung UK](http://www.samsung.com/uk/support/mobile-devices/how-do-i-copy-contacts-from-my-samsung-galaxy-handset-to-my-sd-card-or-vice-versa/)):
1. **Контакты** → ☰ → **Управление контактами** → **Импорт или экспорт контактов** → **Экспорт**.
2. Выбрать «память устройства» (или карту памяти) и, если спросят, какие контакты → **Экспорт**.
3. Файл (**[вторичный]**, [Samsung Community](https://r1.community.samsung.com/t5/galaxy-s/moving-contacts-from-samsung-account-to-google-account/td-p/2587992/page/2):
   `Contacts.vcf`) ложится в корень внутренней памяти; найти его можно в приложении «Мои файлы»
   (по странице Samsung). Оттуда его копируют на компьютер.

**Охват.** **[вторичный]** По Samsung Community экспорт берёт контакты отображаемых аккаунтов
(Samsung account, телефон, Google), поэтому перед экспортом надо включить показ «Все контакты».
Один и тот же человек из нескольких аккаунтов может прийти дублем.

**Формат и notes.** Samsung не документирует ни версию, ни поля. **[вторичный]** Пишет **vCard
2.1**: в [Samsung Community](https://community.samsung.com/uk/conversations/other-galaxy-s-series/contacts-export-as-vcf/eu_12042579)
сказано «Samsung Contacts app is exporting only in the old VCF 2.1 format», категории (группы)
при этом теряются (страница открывается без текста постов, цитата взята из поисковой выдачи); [Univik](https://univik.com/blog/export-android-contacts-to-vcf/): «Samsung
phones write vCard 2.1». **Надёжного свидетельства, что Samsung пишет `NOTE`, не нашлось.**
Другие Android-оболочки (OPPO, Huawei) в разборах выгрузок пишут
`NOTE;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE`, но это тоже **[вторичный]** источник (статьи на
Zhihu и CSDN из поисковой выдачи). → Владельцу с Samsung надо проверить файл: в нём должны быть
строки `NOTE`.

### 3.3. contacts.google.com → Export

**Шаги** ([Google Contacts Help: Export — Computer](https://support.google.com/contacts/answer/7199294?hl=en&co=GENIE.Platform%3DDesktop)):
contacts.google.com → выбрать все (Selection Actions → All) → More actions → **Export** →
формат → **Export**.

Выгружаются только контакты Google-аккаунта. Контакты из памяти телефона и Samsung account сюда
не попадут.

**Форматы.** Официально названы только Google CSV («To back up your contacts, select Google CSV»)
и общая формулировка «download them as a CSV or vCard file». **[вторичный]** В интерфейсе три
варианта: **Google CSV**, **Outlook CSV**, **vCard (for iOS Contacts)**
([emailanalytics.com](https://emailanalytics.com/export-gmail-contacts/),
[sharedcontacts.com](https://sharedcontacts.com/blog/what-is-a-vcf-file)). vCard здесь версии
**3.0, UTF-8**.

**Notes:**
- Google CSV: столбец `Notes` документирован официально
  ([шаблон CSV](https://support.google.com/contacts/answer/15147365?hl=en&co=GENIE.Platform%3DDesktop)).
  Сам Google пишет: «If you can't find a detail about a contact you imported … check the notes
  section», то есть при импорте Google сваливает в заметки то, что не разобрал.
- vCard: официально не описано. **[вторичный]** Заметка приходит в `NOTE` версии 3.0 с `\n`. При
  этом Google **экранирует и двоеточие** (`\:`), чего RFC 2426 не требует
  ([bulwarkmail/webmail#1438](https://github.com/bulwarkmail/webmail/issues/1438), 2026-10;
  тестовые файлы ez-vcard [gmail-single.vcf](https://github.com/mangstadt/ez-vcard/blob/master/src/test/resources/ezvcard/io/text/gmail-single.vcf),
  [gmail-single2.vcf](https://github.com/mangstadt/ez-vcard/blob/master/src/test/resources/ezvcard/io/text/gmail-single2.vcf),
  где `URL:http\://…`). В тех же старых образцах Gmail **пользовательские поля (Custom Field)
  дописаны в конец `NOTE`** строками `Label: value`. Импорт должен понимать, что хвост заметки
  может быть не текстом владельца.
- Фото в vCard из веба, по **[вторичный]** Univik, не входят («photos left out»).

**Google Takeout** тоже отдаёт контакты в vCard: «we export contacts as vCard»
([Google Account Help](https://support.google.com/accounts/answer/3024190)). Это равноценная
альтернатива веб-экспорту.

### 3.4. Не рекомендуем

- **Экспорт на SIM-карту.** Запись телефонной книги SIM (EF_ADN,
  [3GPP TS 31.102 §4.4.2.3](https://www.etsi.org/deliver/etsi_ts/131100_131199/131102/13.05.00_60/ts_131102v130500p.pdf))
  состоит из alpha identifier (имя) и номера. Поля для свободного текста в ней нет.
- **Outlook CSV.** Нужен только для Outlook. Google его не документирует, и нам он ничего не
  даёт.

---

## 4. Подводные камни для импорта (сводка)

1. **Заметки молча теряются на Apple-путях**, если их явно не включить. На iPhone (Lists →
   Export, Share Contact) Notes по умолчанию не отмечены [вторичный]. На Mac нужен флажок
   «Export notes in vCards». Сторонние iOS-приложения без entitlement заметки не видят.
2. **vCard 2.1 + QUOTED-PRINTABLE + CHARSET** (Android, Samsung). Порядок разбора: склеить
   мягкие переносы QP (`=` в конце строки, следующая строка без пробела) → декодировать `=XX`
   в **байты** → декодировать байты по `CHARSET` (обычно UTF-8). UTF-8 последовательность
   кириллической буквы может разорваться мягким переносом, поэтому декодировать в текст можно
   только после склейки. Перевод строки внутри заметки приходит как `=0D=0A` или `=0A`.
   Известный баг сторонних парсеров: всё после первого `=XX` обрезается
   ([Horde #13950](https://bugs.horde.org/ticket/13950)).
3. **Две разные свёртки строк.** В 2.1 у QP мягкий перенос без пробела. В 3.0/4.0 строка
   продолжается после CRLF + пробел/таб, и этот пробел удаляется. Разворачивать надо на уровне
   байтов: RFC 6350 §3.2 предупреждает, что простые writer'ы рвут multi-octet UTF-8. Окончания
   строк бывают CRLF и LF, принимать нужно оба.
4. **Экранирование в 3.0/4.0:** `\n`/`\N` → перевод строки, `\,`, `\;`, `\\`. Плюс нестандартное
   `\:` от Google: разумно трактовать любое `\x` как `x`.
5. **Несколько `NOTE` у одного контакта** (AOSP, RFC 6350 cardinality `*`): собирать все.
6. **Фото раздувают файл.** Base64 внутри `.vcf` (`PHOTO;ENCODING=b` в 3.0,
   `PHOTO;ENCODING=BASE64` в 2.1, где по грамматике спецификации после данных идёт пустая
   строка; AOSP так и пишет). Отключить фото можно на
   Mac (флажок) и на iPhone (снять поле Photo при Export). Импорту `PHOTO` в первой версии
   проще пропускать. **[вторичный]** По Univik 500 контактов с фото дают >100 МБ.
7. **Кодировка файла.** В 3.0 `CHARSET` нет, де-факто UTF-8. Возможен BOM, а у старого macOS и
   UTF-16 BE [вторичный]. Надо определять кодировку, а не падать.
8. **Дни рождения без года.** Apple пишет `BDAY;X-APPLE-OMIT-YEAR=1604:1604-MM-DD`
   [вторичный: [nextcloud/server#4287](https://github.com/nextcloud/server/issues/4287) и
   др.]. Год 1604 означает «год не указан». vCard 4.0 использует `--MMDD`. Импорт должен знать
   обе формы.
9. **Группы и подписи Apple/Google:** `item1.TEL` + `item1.X-ABLabel`. Без поддержки групп
   подписи полей потеряются (сами значения останутся).
10. **Охват аккаунтов и дубли.** iCloud.com видит только iCloud, contacts.google.com только
    Google, экспорт на телефоне берёт выбранные аккаунты. Один человек может прийти несколько
    раз. Дубли обсуждаются в «Not yet specified → Импорт» на карте.

---

## Рекомендация

**Инструкция для владельца**
- **iPhone, основной путь:** Контакты → Lists → долгое нажатие на **All Contacts** → **Export** →
  **Select All Fields** (обязательно, иначе Notes не войдут) → Done → Save to Files или AirDrop
  на компьютер. Нужен iOS 17+ (по вторичным данным iOS 16+). Путь захватывает все аккаунты.
- **iPhone, альтернатива при включённых iCloud Contacts:** icloud.com/contacts → Select All
  Contacts → Export vCard. Если есть Mac: Contacts → Settings → vCard → включить «Export notes in
  vCards» → File → Export → Export vCard. Это единственный путь, где Apple официально
  гарантирует заметки.
- **Android, основной путь:** экспорт в `.vcf` с самого телефона со **всеми** аккаунтами. В
  Google Contacts: Fix & manage / Organize → Export to file. На Samsung: ☰ → Управление
  контактами → Импорт или экспорт → Экспорт → память устройства. Файл с телефона перенести на
  компьютер.
- **Android, альтернатива, если все контакты в Google-аккаунте:** contacts.google.com → Export →
  **vCard (for iOS Contacts)**. Google CSV держать запасным вариантом, если в vCard чего-то не
  окажется.
- **Шаг проверки в инструкции:** открыть файл в текстовом редакторе и найти строки `NOTE`. Если
  их нет, заметки потеряны и путь надо сменить. Не советовать сторонние приложения, Share Contact
  поштучно, SIM, синхронизацию в Finder.

**Что должен читать импорт**
- **Обязательно vCard 3.0** (Apple: iPhone, iCloud.com, Mac; Google web/Takeout) **и vCard 2.1**
  (AOSP/Android, Samsung) с QUOTED-PRINTABLE, CHARSET, мягкими переносами QP, base64 и пустой
  строкой после него.
- **vCard 4.0** терпимо принимать. Это дёшево: тот же разбор плюс UTF-8. Ни один из
  рассмотренных путей его не выдаёт.
- **Google CSV** в первой версии не нужен. Это запасной путь, его можно добавить позже.
- Тестовые файлы для приёмочных тестов импорта: по образцу на каждый путь, где есть кириллица в
  имени и многострочная кириллическая заметка с запятыми, точкой с запятой и двоеточием; дни
  рождения с годом и без; фото; несколько `NOTE`; `item1.`-группы. Лучше всего настоящие
  выгрузки владельца с обезличенными данными, потому что версию vCard и наличие `NOTE` у Samsung
  и Google Contacts на Pixel подтверждают только вторичные источники.
