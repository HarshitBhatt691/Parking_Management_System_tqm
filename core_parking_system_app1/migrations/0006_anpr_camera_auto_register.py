# Generated manually to match models.py cleanly

from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ('core_parking_system_app1', '0005_auto_20261102_1943'),
    ]

    operations = [
        migrations.AddField(
            model_name='vehicle',
            name='entry_source',
            field=models.CharField(
                choices=[('Manual', 'Manual Entry'), ('ANPR', 'ANPR Camera Auto')],
                default='Manual',
                max_length=20,
            ),
        ),
        migrations.CreateModel(
            name='ANPRGateLog',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('camera_id', models.CharField(default='GATE-CAM-01', max_length=30)),
                ('captured_image', models.ImageField(blank=True, null=True, upload_to='anpr_captures/%Y/%m/%d/')),
                ('raw_ocr_text', models.CharField(blank=True, max_length=120)),
                ('detected_plate', models.CharField(blank=True, max_length=20)),
                ('confidence', models.DecimalField(decimal_places=2, default=0.0, max_digits=5)),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('AUTO_REGISTERED', 'Auto-Registered & Barrier Opened'),
                            ('DUPLICATE_BLOCKED', 'Duplicate Active Vehicle Blocked'),
                            ('REJECTED_INVALID_RTO', 'Rejected: Invalid RTO / Unreadable'),
                            ('MANUAL_REVIEW', 'Flagged for Operator Review'),
                        ],
                        default='MANUAL_REVIEW',
                        max_length=30,
                    ),
                ),
                ('notes', models.TextField(blank=True)),
                ('timestamp', models.DateTimeField(default=django.utils.timezone.now)),
                (
                    'assigned_slot',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='anpr_logs',
                        to='core_parking_system_app1.parkingslot',
                    ),
                ),
                (
                    'vehicle',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name='anpr_logs',
                        to='core_parking_system_app1.vehicle',
                    ),
                ),
            ],
            options={
                'ordering': ['-timestamp'],
            },
        ),
    ]
