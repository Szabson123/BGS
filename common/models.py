"""
Słowniki wspólne dla modułów BGS (UR, DOC, ...) – jeden rekord widziany przez wszystkie moduły.
"""
from django.db import models


class Department(models.Model):
    """
    Departament firmy. UR: maszyny i przypisania osób (ur.CurrentDepartment);
    DOC: departament instrukcji – osoby z departamentu dostają powiadomienia o nowych instrukcjach.
    Identyfikatory zostały przejęte z dawnego ur.Department (migracja ur 0024).
    """
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    name = models.CharField(max_length=255, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    def used_outside_doc(self) -> bool:
        """Maszyny albo osoby z UR – usunięcie z panelu DOC skasowałoby przypisania osób."""
        return self.machines.exists() or self.currentdepartments.exists()
