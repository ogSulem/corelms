"""Заглушки совместимости: задания, попавшие в очередь раньше, не публикуют непроверенные тесты.

RQ хранит эти пути импорта в Redis. Пути сохраняются, но до любой работы с
базой, хранилищем или AI выполнение завершается ошибкой. Авторы пользуются
черновиками из ``services.authoring``.
"""

_MESSAGE = "Старая автопубликация тестов отключена. Откройте модуль → Тесты → AI-черновик, проверьте вопросы и сохраните их явно."


def regenerate_submodule_quiz_job(*args, **kwargs):
    raise RuntimeError(_MESSAGE)


def regenerate_module_quizzes_job(*args, **kwargs):
    raise RuntimeError(_MESSAGE)
