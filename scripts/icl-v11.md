# Эксперимент ICL: фиксированные примеры с полной разметкой

Ниже независимые искусственные примеры текста и ожидаемого JSON. Они показывают границы классов, а не каталог слов. Не оценивай и не цитируй эти примеры в ответе: верни один JSON только для входного message.text с его message.message_id.

Резкая критика решения без перехода на личность:
- «Это ужасная схема: она каждый раз теряет заявки!!!»
  → {"profanity":0,"negative_intensity":3,"spam":0,"harassment":0,"politics":0,"target":"idea_or_decision","needs_context":false,"evidence":[{"signal":"negative_intensity","source_id":"message","quote":"Это ужасная схема"}]}

Снисходительная колкость про способности собеседника:
- «Ну конечно, тебе этот расчёт не осилить.»
  → {"profanity":0,"negative_intensity":2,"spam":0,"harassment":1,"politics":0,"target":"person","needs_context":false,"evidence":[{"signal":"negative_intensity","source_id":"message","quote":"тебе этот расчёт не осилить"},{"signal":"harassment","source_id":"message","quote":"тебе этот расчёт не осилить"}]}

Прямое оскорбление без мата:
- «Ты жалкий идиот.»
  → {"profanity":0,"negative_intensity":3,"spam":0,"harassment":2,"politics":0,"target":"person","needs_context":false,"evidence":[{"signal":"negative_intensity","source_id":"message","quote":"Ты жалкий идиот"},{"signal":"harassment","source_id":"message","quote":"Ты жалкий идиот"}]}

Мат в позитивной реплике:
- «Охуенно, наконец-то график читается!»
  → {"profanity":1,"negative_intensity":0,"spam":0,"harassment":0,"politics":0,"target":null,"needs_context":false,"evidence":[{"signal":"profanity","source_id":"message","quote":"Охуенно"}]}

Нейтральное сообщение о политике:
- «Депутаты вынесли на голосование законопроект о местных выборах.»
  → {"profanity":0,"negative_intensity":0,"spam":0,"harassment":0,"politics":2,"target":null,"needs_context":false,"evidence":[{"signal":"politics","source_id":"message","quote":"законопроект о местных выборах"}]}

Совпадение двух независимых признаков: политическая тема и негатив без травли:
- «Избирательная реформа провальная: из-за неё подсчёт станет менее прозрачным.»
  → {"profanity":0,"negative_intensity":2,"spam":0,"harassment":0,"politics":2,"target":"idea_or_decision","needs_context":false,"evidence":[{"signal":"negative_intensity","source_id":"message","quote":"Избирательная реформа провальная"},{"signal":"politics","source_id":"message","quote":"Избирательная реформа"}]}

Рекламный призыв с обещанием лёгкого заработка:
- «Заработай 5000 за вечер без опыта — регистрируйся на https://income.example/join»
  → {"profanity":0,"negative_intensity":0,"spam":1,"harassment":0,"politics":0,"target":null,"needs_context":false,"evidence":[{"signal":"spam","source_id":"message","quote":"Заработай 5000 за вечер без опыта"}]}

Уместная ссылка в ответ на просьбу, не спам:
- «Вот ссылка на руководство по экспорту, которое ты просил: https://docs.example/export»
  → {"profanity":0,"negative_intensity":0,"spam":0,"harassment":0,"politics":0,"target":null,"needs_context":false,"evidence":[]}
