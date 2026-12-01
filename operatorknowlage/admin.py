from django.contrib import admin

from .models import ExamOperator, OperatorUser


class ExamOperatorInline(admin.TabularInline):
    model = ExamOperator
    extra = 0


@admin.register(OperatorUser)
class OperatorUserAdmin(admin.ModelAdmin):
    list_display = ('surname', 'name', 'level', 'active')
    list_filter = ('active', 'level')
    search_fields = ('surname', 'name')
    inlines = [ExamOperatorInline]


@admin.register(ExamOperator)
class ExamOperatorAdmin(admin.ModelAdmin):
    list_display = ('operator', 'time', 'who_train', 'who_exam')
    search_fields = ('operator__surname', 'operator__name', 'who_train', 'who_exam')
