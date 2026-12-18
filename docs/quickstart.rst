Quick Start
===========

Silk is installed like any other Django app.

First install via pip:

.. code-block:: bash

	pip install django-silky

Add the following to your ``settings.py``:

.. code-block:: python

	MIDDLEWARE = [
	    ...
	    'silk.middleware.SilkyMiddleware',
	    ...
	]

	TEMPLATES = [{
	    ...
	    'OPTIONS': {
	        'context_processors': [
	            ...
	            'django.template.context_processors.request',
	        ],
	    },
	}]


	INSTALLED_APPS = [
	    ...
	    'silk.apps.SilkAppConfig'
	]

Add the following to your ``urls.py``:

.. code-block:: python

	urlpatterns += [path('silk', include('silk.urls', namespace='silk'))]

Run ``migrate`` to create Silk's database tables:

.. code-block:: bash

    python manage.py migrate

And voila! Silk will begin intercepting requests and queries which you can inspect by visiting ``/silk/``

Python Snippet Formatting
-------------------------

Silk supports generating Python snippets to reproduce requests.
To enable autopep8 formatting of these snippets, install Silk with the `formatting` extras:

.. code-block:: bash

    pip install "django-silky[formatting]"

Other Installation Options
--------------------------

You can download a release from `GitHub <https://github.com/VaishnavGhenge/django-silky/releases>`_ and then install using pip:

.. code-block:: bash

	pip install django_silky-<version>.tar.gz

You can also install directly from the GitHub repo but please note that this version is not guaranteed to be working:

.. code-block:: bash

	pip install "django-silky @ git+https://github.com/VaishnavGhenge/django-silky.git"
