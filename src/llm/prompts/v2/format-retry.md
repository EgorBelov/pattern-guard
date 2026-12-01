Перепроверь ответ перед отправкой: верни ровно один объект JSON без markdown
и пояснений; только поля profanity, negative_intensity, spam, harassment,
target, evidence, needs_context; числа — целые, а не строки; target = null
ровно при negative_intensity = 0; source_id в каждой цитате равен
message.message_id; цитаты — дословные подстроки message.text без изменений и
многоточий; для нулевых сигналов и негатива 0–1 цитат нет.
