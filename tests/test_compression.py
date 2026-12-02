import gzip

from flask import Response


def test_index_is_gzipped_for_gzip_client(client):
    response = client.get('/', headers={'Accept-Encoding': 'gzip'})

    assert response.status_code == 200
    assert response.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in response.headers.get('Vary', '')
    assert int(response.headers['Content-Length']) == len(response.get_data())
    body = gzip.decompress(response.get_data()).decode('utf-8')
    assert 'NOX工具箱' in body


def test_index_is_gzipped_with_identity_before_gzip(client):
    response = client.get('/', headers={'Accept-Encoding': 'identity;q=0, gzip'})

    assert response.status_code == 200
    assert response.headers['Content-Encoding'] == 'gzip'
    body = gzip.decompress(response.get_data()).decode('utf-8')
    assert 'NOX工具箱' in body


def test_index_is_gzipped_with_nonzero_gzip_q_value(client):
    response = client.get('/', headers={'Accept-Encoding': 'gzip;q=0.9'})

    assert response.status_code == 200
    assert response.headers['Content-Encoding'] == 'gzip'
    body = gzip.decompress(response.get_data()).decode('utf-8')
    assert 'NOX工具箱' in body


def test_index_is_uncompressed_without_accept_encoding(client):
    response = client.get('/')

    assert response.status_code == 200
    assert 'Content-Encoding' not in response.headers
    assert 'NOX工具箱' in response.get_data(as_text=True)


def test_small_response_is_not_compressed(client):
    response = client.get('/healthz', headers={'Accept-Encoding': 'gzip'})

    assert response.status_code == 200
    assert 'Content-Encoding' not in response.headers
    assert response.get_json() == {'status': 'ok'}


def test_already_encoded_response_is_not_compressed_again(app):
    payload = b'pre-compressed payload ' * 64
    encoded = gzip.compress(payload)

    @app.route('/__test_precompressed')
    def precompressed():
        return Response(encoded, mimetype='text/plain',
                        headers={'Content-Encoding': 'gzip'})

    response = app.test_client().get('/__test_precompressed',
                                     headers={'Accept-Encoding': 'gzip'})

    assert response.status_code == 200
    assert response.headers['Content-Encoding'] == 'gzip'
    assert response.get_data() == encoded
    assert gzip.decompress(response.get_data()) == payload
