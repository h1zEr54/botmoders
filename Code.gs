
function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return jsonResponse({
        ok: false,
        error: "Пустой запрос"
      });
    }

    const data = JSON.parse(e.postData.contents);

    // =====================================
    // ПРОВЕРКА ТОКЕНА
    // =====================================

    const savedToken = PropertiesService
      .getScriptProperties()
      .getProperty("SHEETS_TOKEN");

    if (!savedToken || data.token !== savedToken) {
      return jsonResponse({
        ok: false,
        error: "Unauthorized"
      });
    }

    const sheet = SpreadsheetApp
      .getActiveSpreadsheet()
      .getSheetByName("Данные о модераторах");

    if (!sheet) {
      return jsonResponse({
        ok: false,
        error: "Sheet not found"
      });
    }

    // =====================================
    // ПОИСК ПОЛЬЗОВАТЕЛЯ ПО VK ID
    // =====================================

    function findUserRows(userId) {
      const rows = [];
      const lastRow = sheet.getLastRow();
      const wantedId = String(userId).trim();

      for (let row = 2; row <= lastRow; row++) {
        const cell = sheet.getRange(row, 12);
        const richText = cell.getRichTextValue();

        let url = richText ? richText.getLinkUrl() : null;

        if (!url && richText) {
          const runs = richText.getRuns();

          for (const run of runs) {
            if (run.getLinkUrl()) {
              url = run.getLinkUrl();
              break;
            }
          }
        }

        if (!url) {
          url = cell.getFormula() + " " + cell.getDisplayValue();
        }

        const match = String(url).match(/vk\.com\/id(\d+)/i);

        if (match && match[1] === wantedId) {
          rows.push(row);
        }
      }

      return rows;
    }

    function findUserRow(userId) {
      const rows = findUserRows(userId);
      return rows.length ? rows[0] : null;
    }

    // =====================================
    // ПРОВЕРКА ГИПЕРССЫЛОК
    // =====================================

    function hasRichTextLink(richText) {
      if (!richText) {
        return false;
      }

      if (richText.getLinkUrl()) {
        return true;
      }

      const runs = richText.getRuns();

      for (const run of runs) {
        if (run.getLinkUrl()) {
          return true;
        }
      }

      return false;
    }

    // =====================================
    // ИЗМЕНЕНИЕ ДОЛЖНОСТИ
    // =====================================

    if (data.action === "update_position") {
      const sourceRow = findUserRow(data.user_id);

      if (!sourceRow) {
        return jsonResponse({
          ok: false,
          error: "Пользователь не найден в таблице"
        });
      }

      const newRank = String(data.new_rank || "").trim();
      const rank = newRank.toLowerCase();

      let targetRange;

      if (rank === "младший модератор") {
        targetRange = [20, 34];

      } else if (rank === "модератор") {
        targetRange = [14, 18];

      } else if (rank === "старший модератор") {
        targetRange = [8, 12];

      } else if (
        rank === "куратор модерации" ||
        rank === "зам.главного модератора" ||
        rank === "заместитель главного модератора" ||
        rank === "главный модератор"
      ) {
        targetRange = [3, 6];

      } else {
        return jsonResponse({
          ok: false,
          error: "Неизвестная должность: " + newRank
        });
      }

      // Если пользователь уже в нужном блоке
      if (
        sourceRow >= targetRange[0] &&
        sourceRow <= targetRange[1]
      ) {
        sheet.getRange(sourceRow, 3).setValue(newRank);

        // Сбрасываем G — количество дней на должности
        // F не трогаем
        sheet.getRange(sourceRow, 7).setValue(0);

        return jsonResponse({
          ok: true,
          row: sourceRow
        });
      }

      // Поиск свободной строки
      let freeRow = null;

      for (
        let row = targetRange[0];
        row <= targetRange[1];
        row++
      ) {
        const nickname = sheet
          .getRange(row, 2)
          .getDisplayValue()
          .trim();

        if (!nickname) {
          freeRow = row;
          break;
        }
      }

      if (!freeRow) {
        return jsonResponse({
          ok: false,
          error: "В блоке выбранной должности нет свободных строк"
        });
      }

      // Сохраняем исходные данные B:R
      const sourceRange = sheet.getRange(
        sourceRow,
        2,
        1,
        17
      );

      const values = sourceRange.getValues();
      const formulas = sourceRange.getFormulas();
      const richTexts = sourceRange.getRichTextValues();

      // Переносим значения в новую строку
      const targetCells = sheet.getRange(
        freeRow,
        2,
        1,
        17
      );

      targetCells.setValues(values);

      // Восстанавливаем формулы и гиперссылки
      for (let i = 0; i < 17; i++) {
        const targetCell = sheet.getRange(
          freeRow,
          i + 2
        );

        if (formulas[0][i]) {
          targetCell.setFormula(formulas[0][i]);

        } else if (hasRichTextLink(richTexts[0][i])) {
          targetCell.setRichTextValue(richTexts[0][i]);
        }
      }

      // Записываем новую должность
      sheet.getRange(freeRow, 3).setValue(newRank);

      // Сбрасываем G — количество дней на должности
      // F остаётся без изменений
      sheet.getRange(freeRow, 7).setValue(0);

      // Очищаем старую запись, оставляя название должности в C
      sheet.getRange(sourceRow, 2).clearContent();
      sheet.getRange(sourceRow, 4, 1, 15).clearContent();

      return jsonResponse({
        ok: true,
        old_row: sourceRow,
        new_row: freeRow
      });
    }

    // =====================================
    // ПРЕДУПРЕЖДЕНИЯ И ВЫГОВОРЫ
    // =====================================

    if (data.action === "update_stat") {
      const row = findUserRow(data.user_id);

      if (!row) {
        return jsonResponse({
          ok: false,
          error: "Пользователь не найден в таблице"
        });
      }

      const event = String(data.event || "").trim();

      const statActions = {
        "Выдано предупреждение": {
          type: "warning",
          delta: 1
        },

        "Снято предупреждение": {
          type: "warning",
          delta: -1
        },

        "Выдан выговор": {
          type: "reprimand",
          delta: 1
        },

        "Снят выговор": {
          type: "reprimand",
          delta: -1
        }
      };

      const action = statActions[event];

      if (!action) {
        return jsonResponse({
          ok: false,
          error: "Неизвестное событие: " + event
        });
      }

      // P — предупреждения
      const warningCell = sheet.getRange(row, 16);

      // Q — выговоры
      const reprimandCell = sheet.getRange(row, 17);

      // Чтение значений формата 1/2 и 2/3
      function readCounter(cell) {
        const value = String(
          cell.getDisplayValue()
        ).trim();

        const number = parseInt(
          value.split("/")[0],
          10
        );

        return Number.isNaN(number) ? 0 : number;
      }

      let warnings = readCounter(warningCell);
      let reprimands = readCounter(reprimandCell);

      // =====================================
      // ВЫДАЧА ПРЕДУПРЕЖДЕНИЯ
      // =====================================

      if (
        action.type === "warning" &&
        action.delta === 1
      ) {
        // Если два предупреждения превратятся
        // в выговор, но выговоры уже 3/3,
        // не допускаем потерю предупреждения.
        if (warnings >= 1 && reprimands >= 3) {
          return jsonResponse({
            ok: false,
            error: "Нельзя выдать второе предупреждение: у пользователя уже 3/3 выговора"
          });
        }

        warnings++;

        // Автоматическое превращение 2 предупреждений в 1 выговор
        if (warnings >= 2) {
          warnings = 0;
          reprimands++;
        }
      }

      // =====================================
      // СНЯТИЕ ПРЕДУПРЕЖДЕНИЯ
      // =====================================

      else if (
        action.type === "warning" &&
        action.delta === -1
      ) {
        warnings = Math.max(0, warnings - 1);
      }

      // =====================================
      // ВЫДАЧА ВЫГОВОРА ВРУЧНУЮ
      // =====================================

      else if (
        action.type === "reprimand" &&
        action.delta === 1
      ) {
        if (reprimands >= 3) {
          return jsonResponse({
            ok: false,
            error: "У пользователя уже максимальное количество выговоров (3/3)"
          });
        }

        reprimands++;
      }

      // =====================================
      // СНЯТИЕ ВЫГОВОРА
      // =====================================

      else if (
        action.type === "reprimand" &&
        action.delta === -1
      ) {
        reprimands = Math.max(0, reprimands - 1);
      }

      // Записываем значения в формате выпадающего списка
      warningCell.setValue(warnings + "/2");
      reprimandCell.setValue(reprimands + "/3");

      return jsonResponse({
        ok: true,
        row: row,
        warnings: warnings + "/2",
        reprimands: reprimands + "/3"
      });
    }

    // =====================================
    // УДАЛЕНИЕ ПОЛЬЗОВАТЕЛЯ
    // =====================================

    if (data.action === "delete_user") {
      const rows = findUserRows(data.user_id);

      if (rows.length === 0) {
        return jsonResponse({
          ok: false,
          error: "Пользователь не найден в таблице"
        });
      }

      rows.forEach(function(row) {
        // Удаляем данные, но сохраняем должность в C
        sheet.getRange(row, 2).clearContent();
        sheet.getRange(row, 4, 1, 15).clearContent();
      });

      return jsonResponse({
        ok: true,
        deleted: rows.length
      });
    }

    // =====================================
    // ПРОВЕРКА РЕГИСТРАЦИИ
    // =====================================

    if (data.action === "check_user") {
      const row = findUserRow(data.user_id);
      return jsonResponse({ ok: true, exists: Boolean(row), row: row });
    }

    // =====================================
    // ПЕРВАЯ РЕГИСТРАЦИЯ МОДЕРАТОРА
    // =====================================

    if (data.action === "register_user") {
      const userId = String(data.user_id || "").trim();
      if (!/^\\d+$/.test(userId)) {
        return jsonResponse({ ok: false, error: "Некорректный VK ID" });
      }

      if (findUserRow(userId)) {
        return jsonResponse({
          ok: false,
          exists: true,
          error: "Вы уже зарегистрированы в системе. Повторное заполнение анкеты невозможно."
        });
      }

      const nickname = String(data.nickname || "").trim();
      const email = String(data.email || "").trim();
      const timezone = String(data.timezone || "").trim();
      const telegram = String(data.telegram || "").trim();
      const telegramId = String(data.telegram_id || "").trim();
      const forum = String(data.forum || "").trim();
      const discord = String(data.discord || "").trim();
      const discordId = String(data.discord_id || "").trim();
      const age = Number(data.age);
      const appointmentDate = String(data.appointment_date || "").trim();

      if (!nickname || !email || !timezone || !telegram || !telegramId ||
          !forum || !discord || !discordId || !appointmentDate ||
          !Number.isInteger(age) || age < 1 || age > 99) {
        return jsonResponse({ ok: false, error: "Не все поля анкеты заполнены корректно" });
      }

      if (!/^https?:\\/\\//i.test(forum)) {
        return jsonResponse({ ok: false, error: "Ссылка на форум должна начинаться с http:// или https://" });
      }

      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        // Повторная проверка под блокировкой исключает двойное добавление.
        if (findUserRow(userId)) {
          return jsonResponse({
            ok: false,
            exists: true,
            error: "Вы уже зарегистрированы в системе. Повторное заполнение анкеты невозможно."
          });
        }

        const firstRow = 20;
        const lastRow = 34;
        let targetRow = null;
        for (let row = firstRow; row <= lastRow; row++) {
          if (!String(sheet.getRange(row, 2).getDisplayValue()).trim()) {
            targetRow = row;
            break;
          }
        }

        if (!targetRow) {
          return jsonResponse({ ok: false, error: "В блоке младших модераторов нет свободных строк" });
        }

        // B:R — 17 колонок. C — должность; VK и форум записываются
        // как отображаемый текст с настоящими гиперссылками.
        sheet.getRange(targetRow, 2, 1, 17).setValues([[
          nickname,
          "Младший модератор",
          appointmentDate,
          appointmentDate,
          0,
          0,
          email,
          timezone,
          telegram,
          telegramId,
          "",
          "",
          discord,
          discordId,
          "0/2",
          "0/3",
          age
        ]]);

        sheet.getRange(targetRow, 12).setRichTextValue(
          SpreadsheetApp.newRichTextValue()
            .setText("VK")
            .setLinkUrl("https://vk.com/id" + userId)
            .build()
        );
        sheet.getRange(targetRow, 13).setRichTextValue(
          SpreadsheetApp.newRichTextValue()
            .setText("Forum")
            .setLinkUrl(forum)
            .build()
        );

        return jsonResponse({ ok: true, row: targetRow });
      } finally {
        lock.releaseLock();
      }
    }

    // =====================================
    // НЕИЗВЕСТНОЕ ДЕЙСТВИЕ
    // =====================================

    return jsonResponse({
      ok: false,
      error: "Unknown action"
    });

  } catch (error) {
    return jsonResponse({
      ok: false,
      error: String(error)
    });
  }
}


// =====================================
// ОТПРАВКА JSON-ОТВЕТА
// =====================================

function jsonResponse(data) {
  return ContentService
    .createTextOutput(JSON.stringify(data))
    .setMimeType(ContentService.MimeType.JSON);
}