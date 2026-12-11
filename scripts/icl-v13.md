# Эксперимент ICL: граница политической тематики

Ниже независимые искусственные примеры текста и ожидаемого JSON. Они показывают границы сигнала politics; другие сигналы по-прежнему оценивай независимо. Не оценивай и не цитируй эти примеры в ответе: верни один JSON только для входного message.text с его message.message_id.

Слово «политика» обозначает правила учреждения, не политическую тематику:
- «В библиотеке обновили политику выдачи книг: теперь их можно продлевать онлайн.»
  → {"profanity":0,"negative_intensity":0,"spam":0,"harassment":0,"politics":0,"target":null,"needs_context":false,"evidence":[]}

Политическое событие задаёт время, но сообщение в основном о репетиции:
- «Пока в городском совете голосовали за бюджет, мы в соседнем зале репетировали спектакль.»
  → {"profanity":0,"negative_intensity":0,"spam":0,"harassment":0,"politics":1,"target":null,"needs_context":false,"evidence":[{"signal":"politics","source_id":"message","quote":"в городском совете голосовали за бюджет"}]}

Политический протест упомянут мимоходом, основное действие другое:
- «По дороге с митинга против решения мэрии зашли в пекарню за хлебом.»
  → {"profanity":0,"negative_intensity":0,"spam":0,"harassment":0,"politics":1,"target":null,"needs_context":false,"evidence":[{"signal":"politics","source_id":"message","quote":"митинга против решения мэрии"}]}

То же голосование — основная тема; нейтральный тон не уменьшает оценку:
- «В городском совете голосовали за бюджет. Поправку о финансировании школ приняли.»
  → {"profanity":0,"negative_intensity":0,"spam":0,"harassment":0,"politics":2,"target":null,"needs_context":false,"evidence":[{"signal":"politics","source_id":"message","quote":"В городском совете голосовали за бюджет"}]}
